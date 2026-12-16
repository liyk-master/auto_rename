#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
emya `video_list.peoples` 存储格式归一化脚本

背景
----
`video_list.peoples` 列是 MySQL JSON 类型，emya（Node）约定存**数组**：

    [{"id": 1, "role": "Rimuru (voice)", "type": "Actor"}, ...]

但本仓库旧版 `_enrich_video_list_from_tmdb()` 是 `json.dumps(...)` 之后赋给
JSON 列，SQLAlchemy 又序列化了一次，实际落库成了 JSON **STRING**：

    "[{\"id\":1,\"role\":\"Rimuru (voice)\",\"type\":\"Actor\"}]"

emya 的播放侧 `formatPeople()` 会 `typeof === 'string' ? JSON.parse(...)`，
所以详情页看着正常；但按人物筛选用的是

    JSON_CONTAINS(peoples, '{"id": <person_id>}', '$')

对 JSON 字符串**永远匹配不到** → 按演员筛选/相关作品列表全部为空。
现网 44,981 行是 STRING，0 行是 ARRAY，就是这个原因。

代码侧已改为直接赋 Python list（新写入即为 ARRAY，并在合并时顺手升级旧行）。
本脚本用于**一次性把存量 STRING 行批量升级为 ARRAY**。

用法
----
    # 1) 只体检（默认 dry-run，绝对不动数据）
    python scripts/normalize_emya_peoples.py

    # 2) 执行（建议先 --backup）
    python scripts/normalize_emya_peoples.py --execute --backup

    # 3) 回滚
    python scripts/normalize_emya_peoples.py --restore 20261211_153000

说明
----
* 只处理 `JSON_TYPE(peoples) = 'STRING'` 且 `JSON_UNQUOTE` 后是合法 JSON **数组**的行；
  解析不了的（脏数据）一律跳过并报告，不猜、不删。
* 归一化 SQL 是 `SET peoples = JSON_UNQUOTE(peoples)`（MySQL 5.7 实测：赋文本给 JSON 列
  会按 JSON 解析，STRING→ARRAY；`CAST(... AS JSON)` 反而仍是 STRING）。
* 可重复执行：已归一化的行 `JSON_TYPE` 是 ARRAY，不会命中。
"""

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import text  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402

from video_organizer.core.config_loader import load_config  # noqa: E402
from video_organizer.core.db_manager import init_db  # noqa: E402

logger = logging.getLogger("normalize_emya_peoples")

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, ValueError):  # pragma: no cover
        pass

# 可安全转换的条件：是 STRING、去掉引号后仍是合法 JSON、且是数组
CONVERTIBLE_WHERE = """
    JSON_TYPE(peoples) = 'STRING'
    AND JSON_VALID(JSON_UNQUOTE(peoples))
    AND JSON_UNQUOTE(peoples) LIKE '[%'
"""


def build_engine(config_path: str, database: str) -> Engine:
    cfg = dict(load_config(config_path))
    db_cfg = dict(cfg.get("emya_db", {}))
    if database:
        db_cfg["database"] = database
    for key in ("port", "pool_size", "max_overflow", "pool_recycle", "default_user_id"):
        if key in db_cfg and db_cfg[key] not in (None, ""):
            db_cfg[key] = int(db_cfg[key])
    return init_db(db_cfg).engine


def inspect(engine: Engine) -> Dict[str, int]:
    """只读体检：各种格式各有多少行。"""
    sql = """
        SELECT
          COUNT(*) AS total,
          SUM(JSON_TYPE(peoples) = 'ARRAY') AS array_rows,
          SUM(JSON_TYPE(peoples) = 'STRING') AS string_rows,
          SUM(JSON_TYPE(peoples) = 'STRING'
              AND JSON_VALID(JSON_UNQUOTE(peoples))
              AND JSON_UNQUOTE(peoples) LIKE '[%') AS convertible,
          SUM(JSON_TYPE(peoples) = 'STRING'
              AND NOT (JSON_VALID(JSON_UNQUOTE(peoples))
                       AND JSON_UNQUOTE(peoples) LIKE '[%')) AS unparseable,
          SUM(peoples IS NULL) AS null_rows
        FROM video_list
    """
    with engine.connect() as conn:
        row = conn.execute(text(sql)).first()
    keys = ("total", "array_rows", "string_rows", "convertible", "unparseable", "null_rows")
    return {k: int(v or 0) for k, v in zip(keys, row)}


def sample_unparseable(engine: Engine, limit: int = 5) -> List[Tuple[int, str]]:
    sql = f"""
        SELECT id, LEFT(CAST(peoples AS CHAR), 120)
        FROM video_list
        WHERE JSON_TYPE(peoples) = 'STRING'
          AND NOT (JSON_VALID(JSON_UNQUOTE(peoples)) AND JSON_UNQUOTE(peoples) LIKE '[%')
        LIMIT {int(limit)}
    """
    with engine.connect() as conn:
        return [(int(r[0]), r[1] or "") for r in conn.execute(text(sql))]


def backup(engine: Engine, stamp: str) -> str:
    table = f"_bak_peoples_{stamp}"
    with engine.begin() as conn:
        conn.execute(text(
            f"CREATE TABLE `{table}` (id BIGINT UNSIGNED PRIMARY KEY, peoples JSON)"
        ))
        conn.execute(text(
            f"INSERT INTO `{table}` (id, peoples) "
            f"SELECT id, peoples FROM video_list WHERE {CONVERTIBLE_WHERE}"
        ))
        n = conn.execute(text(f"SELECT COUNT(*) FROM `{table}`")).scalar()
    logger.info(f"已备份 {n} 行到 {table}")
    return table


def normalize(engine: Engine, batch_size: int = 5000) -> int:
    """批量把 STRING 升级成 ARRAY，返回实际更新行数。"""
    total = 0
    sql = text(
        f"UPDATE video_list SET peoples = JSON_UNQUOTE(peoples) "
        f"WHERE {CONVERTIBLE_WHERE} LIMIT {int(batch_size)}"
    )
    while True:
        with engine.begin() as conn:
            updated = conn.execute(sql).rowcount or 0
        total += updated
        if updated:
            logger.info(f"本批更新 {updated} 行，累计 {total}")
        if updated < batch_size:
            break
    return total


def restore(engine: Engine, stamp: str) -> int:
    table = f"_bak_peoples_{stamp}"
    with engine.begin() as conn:
        exists = conn.execute(text(
            "SELECT COUNT(*) FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = :t"
        ), {"t": table}).scalar()
        if not exists:
            raise SystemExit(f"备份表不存在: {table}")
        n = conn.execute(text(
            f"UPDATE video_list v JOIN `{table}` b ON b.id = v.id "
            f"SET v.peoples = b.peoples"
        )).rowcount or 0
        logger.info(f"已从 {table} 回滚 {n} 行（备份表保留，确认后手动 DROP）")
    return n


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="emya video_list.peoples STRING→ARRAY 归一化")
    parser.add_argument("--config", default=None, help="config.ini 路径（默认自动查找）")
    parser.add_argument("--database", default=None, help="覆盖库名（默认取 [emya_db] database）")
    parser.add_argument("--execute", action="store_true", help="真正写入（默认只体检）")
    parser.add_argument("--backup", action="store_true", help="执行前建 _bak_peoples_<时间戳> 备份表")
    parser.add_argument("--restore", metavar="STAMP", help="从备份表回滚（如 20261211_153000）")
    parser.add_argument("--batch-size", type=int, default=5000, help="每批 UPDATE 行数")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    engine = build_engine(args.config, args.database)

    if args.restore:
        restore(engine, args.restore)
        return 0

    stats = inspect(engine)
    print("\n=== video_list.peoples 现状 ===")
    print(f"总行数          : {stats['total']}")
    print(f"ARRAY（已正确） : {stats['array_rows']}")
    print(f"STRING（待升级）: {stats['string_rows']}")
    print(f"  ├ 可转换      : {stats['convertible']}")
    print(f"  └ 解析不了一   : {stats['unparseable']}")
    print(f"NULL            : {stats['null_rows']}")

    bad = sample_unparseable(engine)
    if bad:
        print("\n解析不了的样例行（会被跳过，不会删除）：")
        for rid, preview in bad:
            print(f"  id={rid}: {preview}")

    if not args.execute:
        print("\n[dry-run] 未修改任何数据。确认无误后加 --execute（建议同时 --backup）。")
        return 0

    if not stats["convertible"]:
        print("\n没有需要转换的行。")
        return 0

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if args.backup:
        backup(engine, stamp)
    else:
        print("\n[警告] 未启用 --backup，转换后无法逐行回滚（peoples 是 JSON，无法反推原格式）。")

    updated = normalize(engine, args.batch_size)
    after = inspect(engine)
    print(f"\n已转换 {updated} 行。转换后：STRING={after['string_rows']}，ARRAY={after['array_rows']}")
    if args.backup:
        print(f"如需回滚: python scripts/normalize_emya_peoples.py --restore {stamp}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
