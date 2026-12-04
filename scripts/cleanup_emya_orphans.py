#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
emya 媒体库孤儿数据清理脚本

背景
----
emya 库**没有任何外键约束**，"删列表/删季/删集顺带删子表"完全靠应用代码在
Python（本仓库 core/emya）和 Node（emya 主程序）两侧手写。历史上出现过两条漏法：

1. 裸删 `video_list` 行（旧版删除逻辑 / 手工 SQL / 并发竞争）→ season、
   episode、video_media 全部变成孤儿；
2. emya 的 `deleteVideoListTree()` 调 `deleteSeasonTree()` 删季时**不删该季的
   episode** → 孤儿 video_episode。

孤儿 media 行虽然页面看不见，但它的 `content_hash` 仍然占用 `video_media` 上
**全局唯一**的 `uq_video_media_content_hash` 索引 —— 同一个文件之后永远插不进来，
而且 `create_media()` 抛的 IntegrityError 会被上层当成「媒体已存在」吞掉，
表现就是：Media Tracker 里明明有 4 个版本，emya 里只入库了 2 个。

本脚本做的事
------------
只清理「父级已经不存在的残留」：

  media   : video_list_id / video_season_id / video_episode_id 任一父级已消失
            （或父级本身在本次待删集合里）
  season  : video_list_id 已消失
  episode : video_list_id / video_season_id 已消失

顺序必须自底向上：video_subtitle → user_video_record → video_image →
video_media → video_episode → video_season → video_list_title_alias/favorites
（因为库上没有外键，顺序错了就会造出新的孤儿）。

用法
----
    # 1) 只体检，看要删多少（默认就是 dry-run，绝对不动数据）
    python scripts/cleanup_emya_orphans.py

    # 2) 执行：先建 `_bak_orphan_<时间戳>_*` 备份表，再单事务删除
    python scripts/cleanup_emya_orphans.py --execute

    # 3) 从备份表回滚（把行插回去，再删掉备份表）
    python scripts/cleanup_emya_orphans.py --restore 20261204_153000

    # 其他
    python scripts/cleanup_emya_orphans.py --config config.ini --database emya
    python scripts/cleanup_emya_orphans.py --execute --no-backup   # 大库省时间（不可回滚）
    python scripts/cleanup_emya_orphans.py --replay-from FILE      # 清理后打印待重放清单

清理完成后
----------
被释放的 sha256 不会自动补入库，需要重新推一次 Media Tracker 的 new_media 事件
（或重新跑一次网盘整理）。脚本最后会把「本次释放了多少条 sha256」列出来，
加 `--replay-from <json>` 可以把这些哈希写成一份清单，供补推使用。
"""

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import text  # noqa: E402

from video_organizer.core.config_loader import load_config  # noqa: E402
from video_organizer.core.db_manager import init_db  # noqa: E402

logger = logging.getLogger("cleanup_emya_orphans")

# Windows 控制台默认 GBK，中文报告会乱码；能改就改成 UTF-8
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):  # pragma: no cover - 老 Python / 已重定向
        pass

CHUNK = 500  # IN 子句分片大小，避免超长 SQL / 参数上限

# 删除顺序（自底向上）。video_image / user_video_record / favorites 用
# relation_type / 列名区分，见下方 DELETE_SPECS。
BACKUP_TABLES = [
    "video_subtitle",
    "user_video_record",
    "video_image",
    "video_media",
    "video_episode",
    "video_season",
    "video_list_title_alias",
    "favorites",
]

# 每个表怎么按「待删 id 集合」定位要备份/删除的行：
#   (表名, id 列表达式, 待删集合来源)
# 集合来源用占位符：media / episode / season / ghost_list
DELETE_SPECS: List[Tuple[str, str, str]] = [
    ("video_subtitle", "video_media_id", "media"),
    ("user_video_record", "video_media_id", "media"),
    ("user_video_record", "video_season_id", "season"),
    ("user_video_record", "video_episode_id", "episode"),
    ("user_video_record", "video_list_id", "ghost_list"),
    ("video_list_title_alias", "video_list_id", "ghost_list"),
    ("favorites", "relation_id", "ghost_list"),  # 仅 relation_type='vl'
    ("video_image", "relation_id", "season"),    # 仅 relation_type='vs'
    ("video_image", "relation_id", "episode"),   # 仅 relation_type='ve'
    ("video_media", "id", "media"),
    ("video_episode", "id", "episode"),
    ("video_season", "id", "season"),
]


# ---------------------------------------------------------------------------
# 孤儿集合计算
# ---------------------------------------------------------------------------
GHOST_LIST_SQL = """
SELECT DISTINCT x.video_list_id FROM (
    SELECT video_list_id FROM video_season
    UNION SELECT video_list_id FROM video_episode
    UNION SELECT video_list_id FROM video_media
) x LEFT JOIN video_list l ON l.id = x.video_list_id
WHERE l.id IS NULL
"""

GHOST_SEASON_SQL = """
SELECT DISTINCT x.video_season_id FROM (
    SELECT video_season_id FROM video_episode
    UNION SELECT video_season_id FROM video_media
) x LEFT JOIN video_season s ON s.id = x.video_season_id
WHERE x.video_season_id IS NOT NULL AND s.id IS NULL
"""

GHOST_EPISODE_SQL = """
SELECT DISTINCT m.video_episode_id FROM video_media m
LEFT JOIN video_episode e ON e.id = m.video_episode_id
WHERE m.video_episode_id IS NOT NULL AND e.id IS NULL
"""


def _scalars(conn, sql: str, **params) -> List[int]:
    return [int(r[0]) for r in conn.execute(text(sql), params) if r[0] is not None]


def _chunks(seq: Sequence[int], size: int = CHUNK) -> Iterable[Sequence[int]]:
    seq = list(seq)
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def collect_orphans(conn) -> Dict[str, Set[int]]:
    """收集四类 id 集合：幽灵列表 / 幽灵季 / 幽灵集 / 待删行。"""
    ghost_lists = set(_scalars(conn, GHOST_LIST_SQL))
    ghost_seasons = set(_scalars(conn, GHOST_SEASON_SQL))
    ghost_episodes = set(_scalars(conn, GHOST_EPISODE_SQL))

    del_seasons: Set[int] = set()
    if ghost_lists:
        for part in _chunks(sorted(ghost_lists)):
            del_seasons |= set(
                _scalars(
                    conn,
                    "SELECT id FROM video_season WHERE video_list_id IN :ids",
                    ids=tuple(part),
                )
            )

    del_episodes: Set[int] = set()
    season_gone = ghost_seasons | del_seasons
    if ghost_lists:
        for part in _chunks(sorted(ghost_lists)):
            del_episodes |= set(
                _scalars(
                    conn,
                    "SELECT id FROM video_episode WHERE video_list_id IN :ids",
                    ids=tuple(part),
                )
            )
    if season_gone:
        for part in _chunks(sorted(season_gone)):
            del_episodes |= set(
                _scalars(
                    conn,
                    "SELECT id FROM video_episode WHERE video_season_id IN :ids",
                    ids=tuple(part),
                )
            )

    del_media: Set[int] = set()
    episode_gone = ghost_episodes | del_episodes
    for id_set, column in (
        (ghost_lists, "video_list_id"),
        (season_gone, "video_season_id"),
        (episode_gone, "video_episode_id"),
    ):
        for part in _chunks(sorted(id_set)):
            del_media |= set(
                _scalars(
                    conn,
                    f"SELECT id FROM video_media WHERE {column} IN :ids",  # noqa: S608
                    ids=tuple(part),
                )
            )

    return {
        "ghost_list": ghost_lists,
        "ghost_season": ghost_seasons,
        "ghost_episode": ghost_episodes,
        "season": del_seasons,
        "episode": del_episodes,
        "media": del_media,
    }


def count_remaining(conn) -> Dict[str, int]:
    """清理后残量体检（应全为 0）。"""
    return {
        "ghost_list": len(set(_scalars(conn, GHOST_LIST_SQL))),
        "ghost_season": len(set(_scalars(conn, GHOST_SEASON_SQL))),
        "ghost_episode": len(set(_scalars(conn, GHOST_EPISODE_SQL))),
        "dangling_media": conn.execute(
            text(
                """
                SELECT COUNT(*) FROM video_media m
                LEFT JOIN video_list    l ON l.id = m.video_list_id
                LEFT JOIN video_season  s ON s.id = m.video_season_id
                LEFT JOIN video_episode e ON e.id = m.video_episode_id
                WHERE l.id IS NULL
                   OR (m.video_season_id  IS NOT NULL AND s.id IS NULL)
                   OR (m.video_episode_id IS NOT NULL AND e.id IS NULL)
                """
            )
        ).scalar(),
    }


def report(title: str, data: Dict[str, int]) -> None:
    print(f"\n== {title} ==")
    for key, value in data.items():
        print(f"  {key:<16} {value:>8}")


# ---------------------------------------------------------------------------
# 备份 / 删除
# ---------------------------------------------------------------------------
def backup_rows(engine, stamp: str, sets: Dict[str, Set[int]], skip: List[str]) -> Dict[str, int]:
    """把将要删除的行整行复制到 `_bak_orphan_<stamp>_<table>`（含关系表）。"""
    created: Dict[str, Set[str]] = {}
    counts: Dict[str, int] = {}

    with engine.begin() as conn:  # 建表是 DDL，MySQL 会隐式提交，不能和删除同事务
        for table, column, src in DELETE_SPECS:
            if table in skip or not sets.get(src):
                continue
            extra = ""
            if table == "favorites":
                extra = " AND relation_type = 'vl'"
            elif table == "video_image":
                extra = " AND relation_type = 'vs'" if src == "season" else " AND relation_type = 've'"
            bak = f"_bak_orphan_{stamp}_{table}" + (f"_{src}" if table in ("video_image", "user_video_record") else "")
            conn.execute(text(f"DROP TABLE IF EXISTS `{bak}`"))
            conn.execute(text(f"CREATE TABLE `{bak}` LIKE `{table}`"))
            created.setdefault(table, set()).add(bak)
            total = 0
            for part in _chunks(sorted(sets[src])):
                res = conn.execute(
                    text(
                        f"INSERT INTO `{bak}` SELECT t.* FROM `{table}` t "  # noqa: S608
                        f"WHERE t.`{column}` IN :ids{extra}"
                    ),
                    {"ids": tuple(part)},
                )
                total += res.rowcount or 0
            counts[bak] = total
            logger.info("备份 %s -> %s (%d 行)", table, bak, total)

    return counts


def delete_orphans(engine, sets: Dict[str, Set[int]], skip: List[str]) -> Dict[str, int]:
    """单事务按自底向上顺序删除。返回各表删除行数。"""
    deleted: Dict[str, int] = {}
    with engine.begin() as conn:
        for table, column, src in DELETE_SPECS:
            if table in skip or not sets.get(src):
                continue
            extra = ""
            if table == "favorites":
                extra = " AND relation_type = 'vl'"
            elif table == "video_image":
                extra = " AND relation_type = 'vs'" if src == "season" else " AND relation_type = 've'"
            total = 0
            for part in _chunks(sorted(sets[src])):
                res = conn.execute(
                    text(
                        f"DELETE FROM `{table}` WHERE `{column}` IN :ids{extra}"  # noqa: S608
                    ),
                    {"ids": tuple(part)},
                )
                total += res.rowcount or 0
            key = f"{table}.{column}" if table not in ("video_media", "video_episode", "video_season") else table
            deleted[key] = deleted.get(key, 0) + total
            logger.info("删除 %s.%s: %d 行", table, column, total)

        remaining = count_remaining(conn)
        bad = {k: v for k, v in remaining.items() if v}
        if bad:
            raise RuntimeError(f"清理后仍有残留，事务回滚: {bad}")

    return deleted


def restore_from_backup(engine, stamp: str) -> None:
    """把 `_bak_orphan_<stamp>_*` 的行插回原表（INSERT IGNORE），再删掉备份表。"""
    with engine.begin() as conn:
        rows = conn.execute(
            text(
                """
                SELECT table_name FROM information_schema.tables
                WHERE table_schema = DATABASE() AND table_name LIKE :pat
                """
            ),
            {"pat": f"_bak\\_orphan\\_{stamp}\\_%"},
        ).fetchall()
        if not rows:
            raise SystemExit(f"未找到备份表: _bak_orphan_{stamp}_*")

        # 先插父表（video_season/episode/media 顺序），再插引用表
        order = ["video_season", "video_episode", "video_media", "video_image",
                 "video_subtitle", "user_video_record", "video_list_title_alias", "favorites"]

        def rank(name: str) -> int:
            for i, prefix in enumerate(order):
                if f"_{prefix}" in name:
                    return i
            return len(order)

        for (bak,) in sorted(rows, key=lambda r: rank(r[0].lower())):
            target = "_".join(bak.split("_")[4:])
            # 反解 `_bak_orphan_<stamp>_<table>[_<src>]`
            for prefix in order:
                if target == prefix or target.startswith(prefix + "_"):
                    target = prefix
                    break
            res = conn.execute(text(f"INSERT IGNORE INTO `{target}` SELECT * FROM `{bak}`"))  # noqa: S608
            logger.info("回滚 %s -> %s: %d 行", bak, target, res.rowcount or 0)
            conn.execute(text(f"DROP TABLE IF EXISTS `{bak}`"))


def freed_hashes(engine, media_ids: Set[int]) -> List[Dict[str, object]]:
    """清理前把将释放的 sha256 收集起来，供补推/重放使用。"""
    out: List[Dict[str, object]] = []
    with engine.connect() as conn:
        for part in _chunks(sorted(media_ids)):
            rows = conn.execute(
                text(
                    """
                    SELECT content_hash, path_url, file_size
                    FROM video_media WHERE id IN :ids
                      AND content_hash LIKE 'sha256:%'
                    """
                ),
                {"ids": tuple(part)},
            ).fetchall()
            for h, url, size in rows:
                out.append({"content_hash": h, "path_url": url, "file_size": size})
    return out


# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="清理 emya 媒体库孤儿数据（默认 dry-run）")
    parser.add_argument("--config", help="config.ini 路径（默认自动查找）")
    parser.add_argument("--database", help="覆盖 [emya_db] database")
    parser.add_argument("--execute", action="store_true", help="真正执行删除（默认只报告）")
    parser.add_argument("--yes", action="store_true", help="执行时不交互确认")
    parser.add_argument("--no-backup", action="store_true", help="不建备份表（大库省时间，不可回滚）")
    parser.add_argument("--restore", metavar="STAMP", help="从指定时间戳的备份表回滚")
    parser.add_argument("--replay-from", metavar="FILE", help="把释放的 sha256 写成 JSON 清单")
    parser.add_argument("-v", "--verbose", action="store_true", help="详细日志")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    config = load_config(args.config)
    db_config = dict(config.get("emya_db") or {})
    if not db_config:
        raise SystemExit("配置里没有 [emya_db] 段")
    if args.database:
        db_config["database"] = args.database

    db = init_db(db_config)
    engine = db.engine
    print(f"目标库: {db_config.get('host')}:{db_config.get('port')}/{db_config.get('database')}")

    if args.restore:
        restore_from_backup(engine, args.restore)
        print(f"\n已从 _bak_orphan_{args.restore}_* 回滚")
        return 0

    with engine.connect() as conn:
        sets = collect_orphans(conn)
        before = count_remaining(conn)

    summary = {
        "ghost_lists": len(sets["ghost_list"]),
        "ghost_seasons": len(sets["ghost_season"]),
        "ghost_episodes": len(sets["ghost_episode"]),
        "del_video_season": len(sets["season"]),
        "del_video_episode": len(sets["episode"]),
        "del_video_media": len(sets["media"]),
    }
    report("体检（当前库里还有的孤儿）", before)
    report("待清理", summary)

    if not sets["media"] and not sets["season"] and not sets["episode"]:
        print("\n没有需要清理的孤儿数据。")
        return 0

    if args.replay_from:
        hashes = freed_hashes(engine, sets["media"])
        Path(args.replay_from).write_text(
            json.dumps(hashes, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\n已写出 {len(hashes)} 条待重放 sha256: {args.replay_from}")

    if not args.execute:
        print("\n[dry-run] 未改动任何数据。加 --execute 执行（建议先按要求备份）。")
        return 0

    if not args.yes:
        ans = input("\n确认删除以上行？输入 yes 继续: ").strip().lower()
        if ans != "yes":
            print("已取消。")
            return 1

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    skip: List[str] = []
    if not args.no_backup:
        counts = backup_rows(engine, stamp, sets, skip)
        total = sum(counts.values())
        print(f"\n已建备份表 {len(counts)} 张，共 {total} 行（回滚: --restore {stamp}）")
    else:
        print("\n[警告] --no-backup：本次删除不可回滚")

    deleted = delete_orphans(engine, sets, skip)
    report("实际删除", deleted)

    with engine.connect() as conn:
        after = count_remaining(conn)
    report("清理后残留（应全为 0）", after)

    if any(after.values()):
        print("\n⚠️ 仍有残留，请人工检查。")
        return 2
    print("\n✅ 清理完成。被释放的 sha256 需要重新推 Media Tracker new_media 事件才能补入库。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
