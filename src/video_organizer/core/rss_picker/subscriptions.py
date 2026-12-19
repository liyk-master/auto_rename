"""影视手动订阅与追更引擎（参考 MoviePilot 订阅模型，无缝接入 rss_picker 与国产剧洗码链路）"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

TZ8 = timezone(timedelta(hours=8))

_CN_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_CN_SEASON_MAP = {
    "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}
_DESC_TAG_NOISE_RE = re.compile(
    r"^(?:国语|普通话|粤语|英语|韩语|日语|中字|简繁中字|双语|多语|特效字幕|"
    r"HDR(?:10\+?|Vivid)?|DoVi|DV|4K|2160P|1080P|720P|完结|连载|分集|更新|"
    r"官方|首发|禁转|DIY|原创|限免|热门|推荐|国漫|日漫|美剧|韩剧|日剧|国产剧)+$",
    re.I,
)


def now8() -> datetime:
    return datetime.now(TZ8)


def _norm_cmp(s: str) -> str:
    return re.sub(r"[\W_]+", "", (s or "").lower())


def _strip_season_suffix(s: str) -> str:
    txt = (s or "").strip()
    txt = re.sub(r"\s*第\s*[一二三四五六七八九十\d]+\s*[季部期]\s*$", "", txt)
    txt = re.sub(r"\s*Season\s*\d+\s*$", "", txt, flags=re.I)
    txt = re.sub(r"\s+S\d{1,2}\s*$", "", txt, flags=re.I)
    return txt.strip()


def extract_cn_subtitle_from_desc(title: str, desc_text: str) -> str:
    """从 PT 站点列表页拼接的 desc_text 中提取中文片名/副标题片段。"""
    desc = (desc_text or "").strip()
    if not desc:
        return ""
    if title and desc.startswith(title):
        desc = desc[len(title) :].strip()
    desc = re.sub(r"剩余时间[：:]\s*(?:\d+\s*天)?\s*(?:\d+\s*(?:小时|时))?\s*(?:\d+\s*(?:分钟|分))?\s*", "", desc).strip()
    head = desc.split("|", 1)[0].strip()
    if not head:
        return ""
    tokens = head.split()
    kept: List[str] = []
    started = False
    for idx, tok in enumerate(tokens):
        if not started:
            if _DESC_TAG_NOISE_RE.match(tok):
                continue
            if not _CN_CHAR_RE.search(tok):
                rem = " ".join(tokens[idx:])
                if re.match(r"^(?:N/A|HDR|SDR|WEB-DL|BluRay)\b", tok, re.I):
                    continue
                if _CN_CHAR_RE.search(rem) and not _DESC_TAG_NOISE_RE.match(tok):
                    if len(tok) <= 12 and tok.replace("-", "").isalnum():
                        started = True
                        kept.append(tok)
                continue
            started = True
            kept.append(tok)
        else:
            if tok.upper() == "N/A":
                break
            kept.append(tok)
    candidate = " ".join(kept).strip()
    if candidate and _CN_CHAR_RE.search(candidate):
        return candidate
    cleaned = re.split(r"\|\s*(?:导演|主演|全\d+集|第\d+)", desc)[0]
    for seg in reversed(cleaned.split("|")):
        seg = seg.strip()
        if _CN_CHAR_RE.search(seg) and not _DESC_TAG_NOISE_RE.match(seg):
            return seg
    return ""


def extract_chinese_title(raw_name: str = "", desc_text: str = "", title: str = "") -> str:
    """优先从 qB 种子名 `[中文名]`、其次从 PT 副标题 `desc_text` 中提取中文片名。"""
    if raw_name:
        m = re.match(r"^\[([^\]]+)\]", raw_name.strip())
        if m:
            inner = m.group(1).strip()
            if _CN_CHAR_RE.search(inner) and not re.match(r"^(?:1080|2160|720|4k|web|hdr)", inner, re.I):
                return inner
    cn_desc = extract_cn_subtitle_from_desc(title, desc_text)
    if cn_desc:
        return cn_desc
    return ""


def format_display_title(raw_name: str = "", desc_text: str = "", title: str = "") -> Tuple[str, str]:
    """返回 (展示主标题, 提取的中文片名)。若有中文名则在主标题前置 `【中文名】`。"""
    cn = extract_chinese_title(raw_name=raw_name, desc_text=desc_text, title=title)
    base = title or raw_name or cn
    if cn and base and cn not in base:
        return f"【{cn}】{base}", cn
    return base, cn


def init_subscription_tables(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS subscriptions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tmdb_id TEXT DEFAULT '',
            media_type TEXT DEFAULT 'tv',
            title TEXT NOT NULL,
            original_title TEXT DEFAULT '',
            english_title TEXT DEFAULT '',
            year TEXT DEFAULT '',
            season INTEGER DEFAULT 1,
            total_episode INTEGER DEFAULT 0,
            start_episode INTEGER DEFAULT 1,
            downloaded_episodes TEXT DEFAULT '[]',
            poster_path TEXT DEFAULT '',
            overview TEXT DEFAULT '',
            origin_country TEXT DEFAULT '',
            original_language TEXT DEFAULT '',
            keywords TEXT DEFAULT '',
            include_regex TEXT DEFAULT '',
            exclude_regex TEXT DEFAULT '',
            free_only INTEGER DEFAULT 0,
            immediate_upload INTEGER DEFAULT 1,
            wash_mode TEXT DEFAULT 'auto',
            skip_emya_dup INTEGER DEFAULT 0,
            state TEXT DEFAULT 'R',
            last_search_at TEXT DEFAULT '',
            last_match_at TEXT DEFAULT '',
            last_error TEXT DEFAULT '',
            created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS subscription_hits(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sub_id INTEGER NOT NULL,
            torrent_id INTEGER NOT NULL,
            qb_hash TEXT DEFAULT '',
            title TEXT DEFAULT '',
            desc_text TEXT DEFAULT '',
            episode_key TEXT DEFAULT '',
            episodes_json TEXT DEFAULT '[]',
            size_bytes INTEGER DEFAULT 0,
            quality_score INTEGER DEFAULT 0,
            media_class TEXT DEFAULT '',
            status TEXT DEFAULT 'admitted',
            created_at TEXT DEFAULT '',
            UNIQUE(sub_id, torrent_id)
        )"""
    )
    db.commit()


def _parse_json_int_list(raw: Any) -> List[int]:
    if isinstance(raw, list):
        vals = raw
    else:
        try:
            vals = json.loads(raw or "[]")
        except Exception:
            vals = []
    out: Set[int] = set()
    for v in vals or []:
        try:
            iv = int(v)
            if iv > 0:
                out.add(iv)
        except Exception:
            pass
    return sorted(out)


def _row_to_sub_dict(r: sqlite3.Row, hit_count: int = 0) -> Dict[str, Any]:
    eps = _parse_json_int_list(r["downloaded_episodes"])
    total_ep = int(r["total_episode"] or 0)
    start_ep = max(1, int(r["start_episode"] or 1))
    mtype = str(r["media_type"] or "tv")
    if mtype == "movie":
        progress_text = "已命中上传" if 1 in eps else "等待资源"
    elif total_ep > 0:
        expected = max(1, total_ep - start_ep + 1)
        done_cnt = sum(1 for e in eps if start_ep <= e <= total_ep)
        progress_text = f"已追 {done_cnt} / {expected} 集"
    else:
        progress_text = f"已追 {len(eps)} 集" if eps else "等待资源"

    poster_path = str(r["poster_path"] or "").strip()
    poster_url = f"https://image.tmdb.org/t/p/w300{poster_path}" if poster_path.startswith("/") else poster_path
    orig_lang = str(r["original_language"] or "").lower()
    orig_cty = str(r["origin_country"] or "").upper()
    is_domestic = orig_lang in ("zh", "cn") or any(c in ("CN", "HK", "TW") for c in orig_cty.split(",") if c)
    return {
        "id": int(r["id"]),
        "tmdb_id": str(r["tmdb_id"] or ""),
        "media_type": mtype,
        "title": str(r["title"] or ""),
        "original_title": str(r["original_title"] or ""),
        "english_title": str(r["english_title"] or ""),
        "year": str(r["year"] or ""),
        "season": int(r["season"] or 1),
        "total_episode": total_ep,
        "start_episode": start_ep,
        "downloaded_episodes": eps,
        "progress_text": progress_text,
        "poster_path": poster_path,
        "poster_url": poster_url,
        "overview": str(r["overview"] or ""),
        "origin_country": orig_cty,
        "original_language": orig_lang,
        "is_domestic": is_domestic,
        "keywords": str(r["keywords"] or ""),
        "include_regex": str(r["include_regex"] or ""),
        "exclude_regex": str(r["exclude_regex"] or ""),
        "free_only": bool(r["free_only"]),
        "immediate_upload": bool(r["immediate_upload"]),
        "wash_mode": str(r["wash_mode"] or "auto"),
        "skip_emya_dup": bool(r["skip_emya_dup"]),
        "state": str(r["state"] or "R"),
        "hit_count": int(hit_count),
        "last_search_at": str(r["last_search_at"] or ""),
        "last_match_at": str(r["last_match_at"] or ""),
        "last_error": str(r["last_error"] or ""),
        "created_at": str(r["created_at"] or ""),
        "updated_at": str(r["updated_at"] or ""),
    }


def list_subscriptions(db: sqlite3.Connection) -> List[Dict[str, Any]]:
    init_subscription_tables(db)
    counts = {
        int(r[0]): int(r[1])
        for r in db.execute("SELECT sub_id, COUNT(*) FROM subscription_hits GROUP BY sub_id").fetchall()
    }
    rows = db.execute("SELECT * FROM subscriptions ORDER BY CASE state WHEN 'R' THEN 0 WHEN 'S' THEN 1 ELSE 2 END, id DESC").fetchall()
    return [_row_to_sub_dict(r, counts.get(int(r["id"]), 0)) for r in rows]


def get_subscription(db: sqlite3.Connection, sub_id: int) -> Optional[Dict[str, Any]]:
    init_subscription_tables(db)
    r = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    if not r:
        return None
    cnt = db.execute("SELECT COUNT(*) FROM subscription_hits WHERE sub_id=?", (sub_id,)).fetchone()[0]
    return _row_to_sub_dict(r, int(cnt))


def create_subscription(db: sqlite3.Connection, data: Dict[str, Any]) -> Dict[str, Any]:
    init_subscription_tables(db)
    title = str(data.get("title") or "").strip()
    if not title:
        raise ValueError("剧集/影片名称不能为空")
    tmdb_id = str(data.get("tmdb_id") or "").strip()
    mtype = str(data.get("media_type") or "tv").strip().lower()
    if mtype not in ("tv", "movie"):
        mtype = "tv"
    season = max(1, int(data.get("season") or 1)) if mtype == "tv" else 0
    if tmdb_id:
        dup = db.execute(
            "SELECT * FROM subscriptions WHERE tmdb_id=? AND media_type=? AND season=?",
            (tmdb_id, mtype, season),
        ).fetchone()
        if dup:
            raise ValueError(f"已存在相同的订阅记录（ID={dup['id']}）")

    now_iso = now8().isoformat()
    wash_mode = str(data.get("wash_mode") or "auto").strip().lower()
    if wash_mode not in ("auto", "force", "none"):
        wash_mode = "auto"

    cur = db.execute(
        """INSERT INTO subscriptions(
            tmdb_id, media_type, title, original_title, english_title, year, season,
            total_episode, start_episode, downloaded_episodes, poster_path, overview,
            origin_country, original_language, keywords, include_regex, exclude_regex,
            free_only, immediate_upload, wash_mode, skip_emya_dup, state,
            created_at, updated_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            tmdb_id,
            mtype,
            title,
            str(data.get("original_title") or "").strip(),
            str(data.get("english_title") or "").strip(),
            str(data.get("year") or "").strip()[:4],
            season,
            max(0, int(data.get("total_episode") or 0)),
            max(1, int(data.get("start_episode") or 1)),
            json.dumps(_parse_json_int_list(data.get("downloaded_episodes"))),
            str(data.get("poster_path") or "").strip(),
            str(data.get("overview") or "").strip()[:500],
            str(data.get("origin_country") or "").strip(),
            str(data.get("original_language") or "").strip(),
            str(data.get("keywords") or "").strip(),
            str(data.get("include_regex") or "").strip(),
            str(data.get("exclude_regex") or "").strip(),
            1 if data.get("free_only", False) else 0,
            1 if data.get("immediate_upload", True) else 0,
            wash_mode,
            1 if data.get("skip_emya_dup", False) else 0,
            "R",
            now_iso,
            now_iso,
        ),
    )
    db.commit()
    return get_subscription(db, int(cur.lastrowid))  # type: ignore[return-value]


def update_subscription(db: sqlite3.Connection, sub_id: int, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    init_subscription_tables(db)
    existing = db.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    if not existing:
        return None
    allowed_fields = {
        "title", "original_title", "english_title", "year", "season",
        "total_episode", "start_episode", "downloaded_episodes",
        "keywords", "include_regex", "exclude_regex",
        "free_only", "immediate_upload", "wash_mode", "skip_emya_dup", "state",
    }
    sets: List[str] = []
    vals: List[Any] = []
    for k, v in patch.items():
        if k not in allowed_fields or v is None:
            continue
        if k == "downloaded_episodes":
            v = json.dumps(_parse_json_int_list(v))
        elif k in ("free_only", "immediate_upload", "skip_emya_dup"):
            v = 1 if bool(v) else 0
        elif k in ("season", "total_episode", "start_episode"):
            v = int(v)
        elif k == "wash_mode":
            v = str(v).lower()
            if v not in ("auto", "force", "none"):
                continue
        elif k == "state":
            v = str(v).upper()
            if v not in ("R", "S", "C"):
                continue
        else:
            v = str(v).strip()
        sets.append(f"{k}=?")
        vals.append(v)
    if sets:
        sets.append("updated_at=?")
        vals.append(now8().isoformat())
        vals.append(sub_id)
        db.execute(f"UPDATE subscriptions SET {', '.join(sets)} WHERE id=?", tuple(vals))
        db.commit()
    return get_subscription(db, sub_id)


def delete_subscription(db: sqlite3.Connection, sub_id: int) -> bool:
    init_subscription_tables(db)
    cur = db.execute("DELETE FROM subscriptions WHERE id=?", (sub_id,))
    db.execute("DELETE FROM subscription_hits WHERE sub_id=?", (sub_id,))
    db.commit()
    return cur.rowcount > 0


def get_subscription_hits(db: sqlite3.Connection, sub_id: int) -> List[Dict[str, Any]]:
    init_subscription_tables(db)
    rows = db.execute(
        "SELECT * FROM subscription_hits WHERE sub_id=? ORDER BY id DESC LIMIT 100",
        (sub_id,),
    ).fetchall()
    out: List[Dict[str, Any]] = []
    for r in rows:
        disp, cn = format_display_title(desc_text=r["desc_text"], title=r["title"])
        out.append(
            {
                "id": int(r["id"]),
                "sub_id": int(r["sub_id"]),
                "torrent_id": int(r["torrent_id"]),
                "qb_hash": str(r["qb_hash"] or ""),
                "title": str(r["title"] or ""),
                "display_title": disp,
                "cn_title": cn,
                "desc_text": str(r["desc_text"] or ""),
                "episode_key": str(r["episode_key"] or ""),
                "episodes": _parse_json_int_list(r["episodes_json"]),
                "size_gb": round(float(r["size_bytes"] or 0) / (1024 ** 3), 2),
                "quality_score": int(r["quality_score"] or 0),
                "media_class": str(r["media_class"] or ""),
                "status": str(r["status"] or ""),
                "created_at": str(r["created_at"] or ""),
            }
        )
    return out


def search_tmdb_media(tmdb_client: Any, query: str) -> List[Dict[str, Any]]:
    """搜索 TMDB 影视条目，支持关键词或 `tmdb:12345` 直查。"""
    q = (query or "").strip()
    if not q or tmdb_client is None:
        return []
    results: List[Dict[str, Any]] = []
    m_id = re.match(r"^(?:tmdb[:：]?)?(\d{2,9})$", q, re.I)
    if m_id:
        tid = int(m_id.group(1))
        for mt in ("tv", "movie"):
            try:
                det = tmdb_client.get_tv_details(tid, append_to_response="") if mt == "tv" else tmdb_client.get_movie_details(tid, append_to_response="")
                if det and det.get("id"):
                    det["media_type"] = mt
                    results.append(det)
            except Exception:
                pass
    else:
        try:
            res = tmdb_client.search_multi(q)
            if isinstance(res, list):
                results = [x for x in res if x.get("media_type") in ("tv", "movie")]
        except Exception as e:
            logger.warning(f"[subscription] TMDB 搜索异常 ({q}): {e}")

    formatted: List[Dict[str, Any]] = []
    for item in results[:15]:
        mt = item.get("media_type") or ("tv" if item.get("first_air_date") else "movie")
        dstr = str(item.get("first_air_date") or item.get("release_date") or "")
        poster = str(item.get("poster_path") or "")
        orig_cty = item.get("origin_country") or []
        if isinstance(orig_cty, list):
            orig_cty_str = ",".join(str(c) for c in orig_cty)
        else:
            orig_cty_str = str(orig_cty)
        formatted.append(
            {
                "tmdb_id": str(item.get("id") or ""),
                "media_type": mt,
                "title": str(item.get("name") or item.get("title") or ""),
                "original_title": str(item.get("original_name") or item.get("original_title") or ""),
                "year": dstr[:4] if len(dstr) >= 4 else "",
                "poster_path": poster,
                "poster_url": f"https://image.tmdb.org/t/p/w300{poster}" if poster.startswith("/") else "",
                "overview": str(item.get("overview") or "")[:300],
                "vote_average": round(float(item.get("vote_average") or 0), 1),
                "origin_country": orig_cty_str,
                "original_language": str(item.get("original_language") or ""),
            }
        )
    return formatted


def fetch_tmdb_detail(tmdb_client: Any, tmdb_id: int, media_type: str = "tv") -> Dict[str, Any]:
    """获取 TMDB 详情（含中文名、英文名及每季集数信息）。"""
    if tmdb_client is None:
        return {}
    mt = "movie" if str(media_type).lower() == "movie" else "tv"
    zh = tmdb_client.get_tv_details(tmdb_id, append_to_response="", language="zh-CN") if mt == "tv" else tmdb_client.get_movie_details(tmdb_id, append_to_response="", language="zh-CN")
    en = tmdb_client.get_tv_details(tmdb_id, append_to_response="", language="en-US") if mt == "tv" else tmdb_client.get_movie_details(tmdb_id, append_to_response="", language="en-US")
    zh = zh or {}
    en = en or {}
    dstr = str(zh.get("first_air_date") or zh.get("release_date") or en.get("first_air_date") or en.get("release_date") or "")
    poster = str(zh.get("poster_path") or en.get("poster_path") or "")
    orig_cty = zh.get("origin_country") or en.get("origin_country") or []
    if not orig_cty and isinstance(zh.get("production_countries"), list):
        orig_cty = [c.get("iso_3166_1") for c in zh["production_countries"] if c.get("iso_3166_1")]
    orig_cty_str = ",".join(str(c) for c in orig_cty) if isinstance(orig_cty, list) else str(orig_cty)
    seasons = []
    if mt == "tv":
        for s in zh.get("seasons") or []:
            sn = int(s.get("season_number") or 0)
            if sn <= 0:
                continue
            seasons.append(
                {
                    "season_number": sn,
                    "episode_count": int(s.get("episode_count") or 0),
                    "name": str(s.get("name") or f"第 {sn} 季"),
                }
            )
    return {
        "tmdb_id": str(tmdb_id),
        "media_type": mt,
        "title": str(zh.get("name") or zh.get("title") or en.get("name") or en.get("title") or ""),
        "original_title": str(zh.get("original_name") or zh.get("original_title") or ""),
        "english_title": str(en.get("name") or en.get("title") or ""),
        "year": dstr[:4] if len(dstr) >= 4 else "",
        "poster_path": poster,
        "poster_url": f"https://image.tmdb.org/t/p/w300{poster}" if poster.startswith("/") else "",
        "overview": str(zh.get("overview") or en.get("overview") or "")[:500],
        "origin_country": orig_cty_str,
        "original_language": str(zh.get("original_language") or en.get("original_language") or ""),
        "seasons": seasons,
    }


def search_site_torrents(cookie: str, base_url: str, query: str) -> List[Dict[str, Any]]:
    """按关键词直接搜索 NexusPHP 站点种子列表。"""
    from .engine import parse_list_page

    q = (query or "").strip()
    if not cookie or not q:
        return []
    url = f"{base_url.rstrip('/')}/torrents.php?search={urllib.parse.quote(q)}&search_area=0&search_mode=0"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
            "Cookie": cookie,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            html = resp.read().decode("utf-8", "ignore")
    except Exception as e:
        logger.warning(f"[subscription] 站点搜索失败 ({q}): {e}")
        return []
    if "login.php?returnto" in html or "takelogin" in html:
        logger.warning("[subscription] 站点 Cookie 已失效，无法搜索")
        return []
    return parse_list_page(html)


def _extract_explicit_season(title: str, desc_text: str) -> Optional[int]:
    sm = re.search(r"\bS(\d{1,2})(?:E\d{1,4})?\b", title or "", re.I)
    if sm:
        return int(sm.group(1))
    dm = re.search(r"第\s*([一二三四五六七八九十\d]+)\s*季", desc_text or "")
    if dm:
        raw = dm.group(1)
        if raw.isdigit():
            return int(raw)
        if raw in _CN_SEASON_MAP:
            return _CN_SEASON_MAP[raw]
    return None


def _sub_names_for_match(sub: Dict[str, Any]) -> List[str]:
    raw_names: List[str] = []
    for f in (sub.get("title"), sub.get("original_title"), sub.get("english_title")):
        if f and str(f).strip():
            raw_names.append(str(f).strip())
    kw_str = str(sub.get("keywords") or "")
    for part in re.split(r"[,，|;\n]+", kw_str):
        if part.strip():
            raw_names.append(part.strip())

    expanded: List[str] = []
    for n in raw_names:
        for alt in re.split(r"[/／]", n):
            alt = alt.strip()
            if not alt:
                continue
            for v in (alt, _strip_season_suffix(alt)):
                if v and v not in expanded:
                    expanded.append(v)
    return expanded


def _name_matches(sub_names: List[str], cand_names: List[str]) -> bool:
    norm_cands = [(_norm_cmp(c), c) for c in cand_names if _norm_cmp(c)]
    for sn in sub_names:
        ns = _norm_cmp(sn)
        if not ns:
            continue
        is_cjk = bool(_CN_CHAR_RE.search(sn))
        for nc, raw_c in norm_cands:
            if ns == nc:
                return True
            if (is_cjk and len(ns) >= 3) or (not is_cjk and len(ns) >= 6):
                if ns in nc:
                    if is_cjk or re.search(rf"(?:^|[\W_]){re.escape(sn.strip())}(?:$|[\W_]|\d)", raw_c, re.I):
                        return True
    return False


def _match_torrent_for_sub(
    sub: Dict[str, Any],
    it: Dict[str, Any],
    sub_names: List[str],
    downloaded_eps: Set[int],
    already_hit_tids: Set[int],
    has_whole_hit: bool,
) -> Optional[Tuple[str, Set[int], bool, int]]:
    """
    若候选种子匹配当前订阅且包含尚未覆盖的集数，返回 `(episode_key, covered_eps, is_whole, score)`。
    """
    from .engine import (
        _BAD_RELEASE_RE,
        _parse_episode_span,
        parse_episode_group,
        score_candidate,
    )

    tid = int(it["id"])
    if tid in already_hit_tids:
        return None
    if int(it.get("seeders") or 0) < 1:
        return None
    if sub.get("free_only") and not it.get("free"):
        return None

    title = str(it.get("title") or "")
    desc = str(it.get("desc_text") or "")
    cat = str(it.get("category") or "tv")
    haystack = f"{title} {desc}"

    inc_re = str(sub.get("include_regex") or "").strip()
    if inc_re:
        try:
            if not re.search(inc_re, haystack, re.I):
                return None
        except re.error:
            if inc_re.lower() not in haystack.lower():
                return None

    exc_re = str(sub.get("exclude_regex") or "").strip()
    if exc_re:
        try:
            if re.search(exc_re, haystack, re.I):
                return None
        except re.error:
            if exc_re.lower() in haystack.lower():
                return None

    allow_disc = bool(inc_re and re.search(r"remux|bdmv|bdiso", inc_re, re.I))
    if not allow_disc and _BAD_RELEASE_RE.search(title):
        return None

    cand_base, cand_year, _, cand_ekey = parse_episode_group(title, desc, cat)
    cand_cn = extract_cn_subtitle_from_desc(title, desc)
    cand_names: List[str] = [cand_base]
    if cand_cn:
        for seg in re.split(r"[/／]", cand_cn):
            seg = seg.strip()
            if seg:
                cand_names.extend([seg, _strip_season_suffix(seg)])
                stripped_num = re.sub(r"\s*\d+$", "", seg).strip()
                if stripped_num and stripped_num != seg:
                    cand_names.append(stripped_num)

    if not _name_matches(sub_names, cand_names):
        return None

    mtype = sub.get("media_type") or "tv"
    if mtype == "movie":
        if cat == "tv" or cand_ekey != "whole":
            return None
        sub_y = str(sub.get("year") or "").strip()
        if sub_y.isdigit() and cand_year.isdigit() and abs(int(sub_y) - int(cand_year)) > 1:
            return None
        if 1 in downloaded_eps:
            return None
        sc = score_candidate(title, int(it.get("size_bytes") or 0), it.get("media_class") or "foreign")
        return ("movie", {1}, False, sc)

    sub_season = max(1, int(sub.get("season") or 1))
    cand_season = _extract_explicit_season(title, desc)
    if cand_season is not None:
        if cand_season != sub_season:
            return None
    elif sub_season > 1:
        has_num_in_cn = bool(re.search(rf"(?:^|\D){sub_season}(?:\s|$)", cand_cn or ""))
        if not has_num_in_cn:
            return None

    start_ep = max(1, int(sub.get("start_episode") or 1))
    total_ep = max(0, int(sub.get("total_episode") or 0))
    ep_span = _parse_episode_span(cand_ekey)

    if ep_span is not None:
        raw_eps = set(range(ep_span[0], ep_span[1] + 1))
        target_eps = {e for e in raw_eps if e >= start_ep and (total_ep <= 0 or e <= total_ep)}
        if not target_eps or target_eps.issubset(downloaded_eps):
            return None
        sc = score_candidate(title, int(it.get("size_bytes") or 0), it.get("media_class") or "foreign")
        return (cand_ekey, target_eps, False, sc)

    if total_ep > 0:
        target_eps = set(range(start_ep, total_ep + 1))
        if target_eps.issubset(downloaded_eps):
            return None
    else:
        if has_whole_hit:
            return None
        target_eps = set()
    sc = score_candidate(title, int(it.get("size_bytes") or 0), it.get("media_class") or "foreign")
    return ("whole", target_eps, True, sc)


def sync_subscription_hit_statuses(db: sqlite3.Connection, qb_by_hash: Dict[str, Dict[str, Any]]) -> None:
    """将 subscription_hits 的状态与 qBittorrent / candidates 同步，并在全部追完时自动完成订阅。"""
    init_subscription_tables(db)
    from .engine import _parse_qb_tags

    active_hits = db.execute(
        "SELECT id, sub_id, qb_hash, status FROM subscription_hits WHERE status IN ('admitted','comparing','ready','seeding')"
    ).fetchall()
    failed_subs: Set[int] = set()
    for hrow in active_hits:
        qh = str(hrow["qb_hash"] or "").lower()
        if not qh:
            continue
        qt = qb_by_hash.get(qh)
        if not qt:
            cand = db.execute("SELECT verdict FROM candidates WHERE LOWER(qb_hash)=?", (qh,)).fetchone()
            new_st = "failed" if (cand and cand["verdict"] in ("eliminated", "stalled")) else "done"
        else:
            tags = set(_parse_qb_tags(qt))
            if "picker-seeding" in tags:
                new_st = "seeding"
            elif "picker-ready" in tags:
                new_st = "ready"
            elif "picker-hold" in tags:
                new_st = "comparing"
            else:
                new_st = "admitted"
        if new_st != hrow["status"]:
            db.execute("UPDATE subscription_hits SET status=? WHERE id=?", (new_st, hrow["id"]))
            if new_st == "failed":
                failed_subs.add(int(hrow["sub_id"]))

    for sid in failed_subs:
        valid_eps: Set[int] = set()
        for r in db.execute(
            "SELECT episodes_json FROM subscription_hits WHERE sub_id=? AND status!='failed'",
            (sid,),
        ).fetchall():
            valid_eps.update(_parse_json_int_list(r["episodes_json"]))
        db.execute(
            "UPDATE subscriptions SET downloaded_episodes=? WHERE id=?",
            (json.dumps(sorted(valid_eps)), sid),
        )

    subs = db.execute("SELECT * FROM subscriptions WHERE state='R'").fetchall()
    now_iso = now8().isoformat()
    for sr in subs:
        sid = int(sr["id"])
        eps = set(_parse_json_int_list(sr["downloaded_episodes"]))
        total_ep = int(sr["total_episode"] or 0)
        start_ep = max(1, int(sr["start_episode"] or 1))
        done_goal = (sr["media_type"] == "movie" and 1 in eps) or (
            sr["media_type"] == "tv" and total_ep > 0 and set(range(start_ep, total_ep + 1)).issubset(eps)
        )
        if not done_goal:
            continue
        pending_cnt = db.execute(
            "SELECT COUNT(*) FROM subscription_hits WHERE sub_id=? AND status IN ('admitted','comparing','ready')",
            (sid,),
        ).fetchone()[0]
        if pending_cnt == 0:
            db.execute("UPDATE subscriptions SET state='C', updated_at=? WHERE id=?", (now_iso, sid))
    db.commit()


def run_subscriptions_cycle(
    service: Any,
    qb: Any,
    db: sqlite3.Connection,
    qb_by_hash: Dict[str, Dict[str, Any]],
    polled_items: Optional[List[Dict[str, Any]]] = None,
    target_sub_id: Optional[int] = None,
    force_site_search: bool = False,
) -> Dict[str, Any]:
    """
    执行一轮订阅匹配与触发下载：
    - polled_items: 刚抓取的列表页候选（0 额外 HTTP 成本）
    - 当 force_site_search=True 或距上次站点主动搜索超过 20 分钟时，直接按订阅剧名搜站内历史资源
    """
    site_base_url = str(getattr(service, "site_base_url", "") or "")

    init_subscription_tables(db)
    result: Dict[str, Any] = {"matched": 0, "admitted": 0, "searched": 0, "errors": []}

    if target_sub_id is not None:
        sub_rows = db.execute("SELECT * FROM subscriptions WHERE id=?", (target_sub_id,)).fetchall()
    else:
        sub_rows = db.execute("SELECT * FROM subscriptions WHERE state='R' ORDER BY id DESC").fetchall()
    if not sub_rows:
        return result

    cookie = service.get_cookie()
    now_dt = now8()
    now_iso = now_dt.isoformat()
    search_cache: Dict[str, List[Dict[str, Any]]] = {}

    for sr in sub_rows:
        sub = _row_to_sub_dict(sr)
        sid = sub["id"]
        sub_names = _sub_names_for_match(sub)
        if not sub_names:
            continue

        pool_map: Dict[int, Dict[str, Any]] = {}
        for it in polled_items or []:
            pool_map[int(it["id"])] = it

        need_search = force_site_search
        if not need_search:
            last_s = sub.get("last_search_at") or ""
            if not last_s:
                need_search = True
            else:
                try:
                    dt_s = datetime.fromisoformat(last_s)
                    if dt_s.tzinfo is None:
                        dt_s = dt_s.replace(tzinfo=TZ8)
                    if (now_dt - dt_s).total_seconds() >= 20 * 60:
                        need_search = True
                except Exception:
                    need_search = True

        if need_search and cookie and site_base_url:
            search_terms: List[str] = []
            for cand_q in (sub["title"], sub.get("english_title"), sub.get("original_title")):
                cq = _strip_season_suffix(str(cand_q or ""))
                if cq and cq not in search_terms:
                    search_terms.append(cq)
            for kw in re.split(r"[,，|;\n]+", str(sub.get("keywords") or "")):
                kw = kw.strip()
                if kw and kw not in search_terms:
                    search_terms.append(kw)
                if len(search_terms) >= 3:
                    break

            for term in search_terms[:2]:
                if term not in search_cache:
                    search_cache[term] = search_site_torrents(cookie, site_base_url, term)
                    result["searched"] += 1
                    time.sleep(0.25)
                for it in search_cache[term]:
                    pool_map[int(it["id"])] = it
            db.execute("UPDATE subscriptions SET last_search_at=?, updated_at=? WHERE id=?", (now_iso, now_iso, sid))

        if not pool_map:
            continue

        hit_rows = db.execute(
            "SELECT torrent_id, episode_key, status FROM subscription_hits WHERE sub_id=?",
            (sid,),
        ).fetchall()
        already_hit_tids = {int(hr["torrent_id"]) for hr in hit_rows if hr["status"] != "failed"}
        has_whole_hit = any(hr["episode_key"] == "whole" and hr["status"] != "failed" for hr in hit_rows)
        downloaded_eps: Set[int] = set(sub["downloaded_episodes"])

        matched_list: List[Tuple[Dict[str, Any], str, Set[int], bool, int]] = []
        for it in pool_map.values():
            m_res = _match_torrent_for_sub(sub, it, sub_names, downloaded_eps, already_hit_tids, has_whole_hit)
            if m_res is not None:
                ep_key, cov_eps, is_whole, sc = m_res
                matched_list.append((it, ep_key, cov_eps, is_whole, sc))

        if not matched_list:
            continue

        best_by_key: Dict[str, Tuple[Dict[str, Any], str, Set[int], bool, int]] = {}
        for item_tup in matched_list:
            it, ep_key, cov_eps, is_whole, sc = item_tup
            prev = best_by_key.get(ep_key)
            key_rank = (sc, int(it.get("seeders") or 0), int(it.get("size_bytes") or 0))
            if prev is None:
                best_by_key[ep_key] = item_tup
            else:
                prev_it, _, _, _, prev_sc = prev
                prev_rank = (prev_sc, int(prev_it.get("seeders") or 0), int(prev_it.get("size_bytes") or 0))
                if key_rank > prev_rank:
                    best_by_key[ep_key] = item_tup

        winners = list(best_by_key.values())
        has_whole_winner = any(w[3] for w in winners)
        if has_whole_winner:
            winners = [w for w in winners if w[3]]

        winners.sort(key=lambda w: (0 if w[3] else 1, -w[4], int(w[0]["id"])))

        dfree_gb = service._disk_free_gb()
        sub_save_path = f"{service.save_path}/subs"
        for it, ep_key, cov_eps, is_whole, sc in winners:
            if not is_whole and cov_eps and cov_eps.issubset(downloaded_eps):
                continue
            tid = int(it["id"])
            size_b = int(it.get("size_bytes") or 0)
            size_gb = size_b / (1024 ** 3)
            if dfree_gb - size_gb < max(5.0, float(getattr(service, "disk_reserve_gb", 10.0)) * 0.5):
                logger.warning(f"[subscription] 磁盘空间不足 ({dfree_gb:.1f}G)，暂缓下载订阅 {sub['title']} id={tid}")
                continue
            if not service.passkey:
                logger.warning("[subscription] 未配置 passkey，无法添加种子")
                continue

            result["matched"] += 1
            tags = ["picker", "picker-sub"]
            if sub["immediate_upload"]:
                tags.append("picker-ready")
            else:
                tags.append("picker-hold")
            if not sub["skip_emya_dup"]:
                tags.append("picker-bypass-emya")

            mclass = str(it.get("media_class") or "foreign")
            is_dom = (mclass == "domestic_tv") or sub["is_domestic"]
            if sub["wash_mode"] == "force" or (sub["wash_mode"] == "auto" and is_dom):
                tags.append("picker-wash")
            elif sub["wash_mode"] == "none":
                tags.append("picker-nowash")

            if getattr(service, "dry_run", False):
                logger.info(f"[subscription][dry_run] 命中订阅 {sub['title']}: id={tid} {it['title'][:50]}")
                continue

            h, st = qb.add_torrent(tid, service.passkey, tags, savepath=sub_save_path, stopped=False)
            if not h:
                err_msg = f"添加种子失败 id={tid}: {st}"
                logger.warning(f"[subscription] {err_msg}")
                result["errors"].append(err_msg)
                db.execute("UPDATE subscriptions SET last_error=?, updated_at=? WHERE id=?", (err_msg[:200], now_iso, sid))
                continue

            h_low = h.lower()
            verdict_val = "ready" if sub["immediate_upload"] else "comparing"
            reason_val = f"sub:{sid}"
            db.execute(
                """INSERT INTO candidates(
                    torrent_id, title, size_bytes, free, free2x, snatched, pub_time,
                    group_key, verdict, reason, decided_at, qb_hash, domestic,
                    media_class, seeders, category, desc_text, free_left_hours,
                    first_seen_at, quality_score
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(torrent_id) DO UPDATE SET
                    verdict=excluded.verdict,
                    reason=excluded.reason,
                    decided_at=excluded.decided_at,
                    qb_hash=excluded.qb_hash,
                    desc_text=excluded.desc_text,
                    seeders=excluded.seeders,
                    quality_score=excluded.quality_score""",
                (
                    tid, it["title"], size_b, int(it.get("free") or 0), int(it.get("free2x") or 0),
                    int(it.get("snatched") or 0),
                    it["pub"].isoformat() if hasattr(it.get("pub"), "isoformat") else str(it.get("pub") or now_iso),
                    it.get("group_key") or "", verdict_val, reason_val, now_iso, h_low,
                    1 if is_dom else 0, mclass, int(it.get("seeders") or 0),
                    str(it.get("category") or "tv"), str(it.get("desc_text") or ""),
                    it.get("free_left_hours"), now_iso, sc,
                ),
            )

            db.execute(
                """INSERT INTO subscription_hits(
                    sub_id, torrent_id, qb_hash, title, desc_text, episode_key,
                    episodes_json, size_bytes, quality_score, media_class, status, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(sub_id, torrent_id) DO UPDATE SET
                    qb_hash=excluded.qb_hash,
                    status=excluded.status,
                    created_at=excluded.created_at""",
                (
                    sid, tid, h_low, it["title"], str(it.get("desc_text") or ""),
                    ep_key, json.dumps(sorted(cov_eps)), size_b, sc, mclass,
                    verdict_val, now_iso,
                ),
            )

            downloaded_eps.update(cov_eps)
            if is_whole and sub["total_episode"] > 0:
                downloaded_eps.update(range(sub["start_episode"], sub["total_episode"] + 1))

            db.execute(
                "UPDATE subscriptions SET downloaded_episodes=?, last_match_at=?, last_error='', updated_at=? WHERE id=?",
                (json.dumps(sorted(downloaded_eps)), now_iso, now_iso, sid),
            )
            qb_by_hash[h_low] = {
                "hash": h,
                "size": size_b,
                "tags": ", ".join(tags),
                "progress": 0,
                "state": "queuedDL",
                "added_on": int(time.time()),
            }
            dfree_gb -= size_gb
            result["admitted"] += 1
            logger.info(
                f"[subscription] 订阅「{sub['title']}」命中并下发 ({ep_key} | {'洗码' if 'picker-wash' in tags else '直传'} | {size_gb:.2f}G): {it['title'][:55]}"
            )

    db.commit()
    return result
