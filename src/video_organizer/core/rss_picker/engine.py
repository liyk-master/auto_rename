"""
rss_picker: 先下载后对比 + 100GB 做种缓冲池 + 延迟秒传调度引擎

核心流程:
  1. poll   : 轮询站点列表页，解析分类(tv/anime/movie)、中文分集、做种数、剩余免费期
  2. admit  : 免费且有做种的新种 0 延迟抢下进 100GB 池，统一打 picker,picker-hold 标签
              (国产剧/国外剧/动漫均先高速落盘并在池内同时做种)
  3. compare: 同剧/同集对比窗口到期(默认 6h)后，按画质评分选出唯一 1 个冠军并锁定 group_key，
              淘汰其余版本直接删种删文件（0 出站上传损耗）
  4. route  :
     - 国产剧(domestic_tv): 摘除 picker-hold，由 auto_rename 洗码上传 139 并删种
     - 国外剧/电影/动漫(foreign/anime): 不洗码，打 picker-wait-<ts> 标签尽可能留在 100G 池
       等待全网触发 139 秒传；若池达水位上限，按 FIFO 自动唤醒等最久的种子出池
  5. wake   : 到期或手动唤醒的种子移除等待标签后，由 qbittorrent_monitor 5 秒内自动接管上传删种
"""

from __future__ import annotations

import hashlib
import html as _html
import http.cookiejar
import json
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

TZ8 = timezone(timedelta(hours=8))
# PT 站点地址由配置 [rss_picker] site_base_url 提供（NexusPHP 风格站点），默认空=不抓取
DEFAULT_SITE_BASE_URL = ""
_HISTORY_LIMIT = 20

_INSTANCE: Optional["RssPickerService"] = None
_INSTANCE_LOCK = threading.Lock()


def get_rss_picker() -> Optional["RssPickerService"]:
    with _INSTANCE_LOCK:
        return _INSTANCE


def set_rss_picker(service: Optional["RssPickerService"]) -> None:
    global _INSTANCE
    with _INSTANCE_LOCK:
        _INSTANCE = service


def now8() -> datetime:
    return datetime.now(TZ8)


_UPLOAD_STAT_LOCK = threading.Lock()


def _default_rss_db_path() -> Path:
    inst = get_rss_picker()
    if inst is not None and getattr(inst, "db_path", None) is not None:
        return Path(inst.db_path)
    data_root = Path("/app/data") if Path("/app/data").exists() else Path("data")
    d = data_root / "rss_picker"
    d.mkdir(parents=True, exist_ok=True)
    return d / "rss_picker.db"


def _ensure_ledger_schema(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS ledger(
        date TEXT PRIMARY KEY,
        admit_cost REAL DEFAULT 0,
        admitted INT DEFAULT 0,
        hits INT DEFAULT 0,
        misses INT DEFAULT 0,
        real_upload_gb REAL DEFAULT 0,
        real_upload_count INT DEFAULT 0,
        rapid_upload_gb REAL DEFAULT 0,
        rapid_upload_count INT DEFAULT 0
    )"""
    )
    lcols = {r[1] for r in db.execute("PRAGMA table_info(ledger)").fetchall()}
    for col, typ in {
        "real_upload_gb": "REAL DEFAULT 0",
        "real_upload_count": "INT DEFAULT 0",
        "rapid_upload_gb": "REAL DEFAULT 0",
        "rapid_upload_count": "INT DEFAULT 0",
    }.items():
        if col not in lcols:
            db.execute(f"ALTER TABLE ledger ADD COLUMN {col} {typ}")


def record_139_upload_stat(
    size_bytes: int,
    is_rapid: bool = False,
    db_path: Optional[Path] = None,
    date_str: Optional[str] = None,
) -> None:
    """累加每日 139 上传量（区分真实上传与秒传，单位 GiB 与文件数）"""
    if size_bytes <= 0:
        return
    target_db = Path(db_path) if db_path is not None else _default_rss_db_path()
    target_db.parent.mkdir(parents=True, exist_ok=True)
    d_str = date_str or now8().strftime("%Y-%m-%d")
    gb = float(size_bytes) / (1024 ** 3)
    with _UPLOAD_STAT_LOCK:
        # sqlite3 连接的上下文管理器只做 commit/rollback 不关闭，必须 closing() 防泄漏
        with closing(sqlite3.connect(str(target_db), timeout=15)) as db:
            _ensure_ledger_schema(db)
            db.execute("INSERT OR IGNORE INTO ledger(date) VALUES (?)", (d_str,))
            if is_rapid:
                db.execute(
                    "UPDATE ledger SET rapid_upload_gb=COALESCE(rapid_upload_gb,0)+?, "
                    "rapid_upload_count=COALESCE(rapid_upload_count,0)+1 WHERE date=?",
                    (gb, d_str),
                )
            else:
                db.execute(
                    "UPDATE ledger SET real_upload_gb=COALESCE(real_upload_gb,0)+?, "
                    "real_upload_count=COALESCE(real_upload_count,0)+1 WHERE date=?",
                    (gb, d_str),
                )
            db.commit()


_BAD_RELEASE_RE = re.compile(
    r"(?:^|[^a-z0-9])(remux|bdmv|bdiso|cam|hdcam|telesync|hdts|hdtc|dvdscr|dvdrip|complete[.\s]+(?:uhd[.\s]+)?blu-?ray)(?:[^a-z0-9]|$)|-(?:diy|untouched)\b|diy@",
    re.I,
)
_SERIES_SIGNAL_RE = re.compile(
    r"\bS\d{1,2}\b|\bEP?\d{1,4}\b|\bSeason\s*\d+|全\s*\d+\s*[集话期]|第\s*\d+\s*[季集话期]|分集|更新至",
    re.I,
)
_UPLOADABLE_VIDEO_EXTS = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".strm")


def _has_supported_media_in_torrent(raw: Optional[bytes]) -> bool:
    """检查种子内是否包含至少一个可上传视频文件，过滤仅含 BDMV/.m2ts/.iso 的原盘目录。"""
    if not raw:
        return True
    try:
        _, files = _extract_torrent_files(raw)
    except Exception:
        return True
    if not files:
        return True
    return any(str(rel or "").strip().lower().endswith(_UPLOADABLE_VIDEO_EXTS) for _, rel, _ in files)


def _infer_emya_lookup_vtypes(category: str, sxx: str, ekey: str, title: str, desc: str) -> List[str]:
    """推断 Emya 查重应查询的 media type（对 anime/doc 单片支持 movie/tv 双向回退）。"""
    if category == "movie" or sxx == "movie":
        return ["movie"]
    if category in ("anime", "doc") and ekey == "whole":
        combined = f"{title or ''} {desc or ''}"
        if "剧场版" in combined or not _SERIES_SIGNAL_RE.search(combined):
            return ["movie", "tv"]
        return ["tv", "movie"]
    return ["tv"]


def _strip_tags(s: str) -> str:
    s = re.sub(r"<script.*?</script>", "", s or "", flags=re.S)
    s = re.sub(r"<[^>]+>", " ", s)
    s = _html.unescape(_html.unescape(s))
    return re.sub(r"\s+", " ", s).strip()


_VIDEO_EXTS_SET = {".mp4", ".mkv", ".ts", ".avi", ".mov", ".m2ts", ".flv", ".wmv"}


def _extract_ep_from_filename(rel_path: str) -> Optional[int]:
    """从种子内相对路径/文件名提取集号"""
    fn = rel_path.rsplit("/", 1)[-1]
    for pat in (
        r"\bS\d{1,2}E(\d{1,4})\b",
        r"(?<![a-z0-9])E(\d{1,4})(?![a-z0-9])",
        r"第\s*(\d{1,4})\s*集",
        r"(?<![a-z0-9])EP(\d{1,4})(?![a-z0-9])",
    ):
        m = re.search(pat, fn, re.I)
        if m:
            return int(m.group(1))
    return None


def _extract_torrent_files(raw: bytes) -> Tuple[str, List[Tuple[int, str, int]]]:
    """从 bencode .torrent 提取 (顶层目录名, [(index, rel_path, size_bytes), ...])"""
    if not raw or not raw.startswith(b"d"):
        return "", []
    n = len(raw)

    def _dec(idx: int):
        ch = raw[idx : idx + 1]
        if ch == b"i":
            e = raw.index(b"e", idx + 1)
            return int(raw[idx + 1 : e]), e + 1
        if ch == b"l":
            idx += 1
            out = []
            while raw[idx : idx + 1] != b"e":
                v, idx = _dec(idx)
                out.append(v)
            return out, idx + 1
        if ch == b"d":
            idx += 1
            out = {}
            while raw[idx : idx + 1] != b"e":
                k, idx = _dec(idx)
                v, idx = _dec(idx)
                out[k] = v
            return out, idx + 1
        c = raw.index(b":", idx)
        slen = int(raw[idx:c])
        s0 = c + 1
        return raw[s0 : s0 + slen], s0 + slen

    try:
        idx = 1
        while idx < n and raw[idx : idx + 1] != b"e":
            k, idx = _dec(idx) if raw[idx : idx + 1].isdigit() else (b"", idx)
            if not k and raw[idx : idx + 1] not in (b"i", b"l", b"d"):
                break
            if k == b"info" and raw[idx : idx + 1] == b"d":
                info_dict, _ = _dec(idx)
                tname = info_dict.get(b"name", b"").decode("utf-8", "ignore")
                if b"files" in info_dict and isinstance(info_dict[b"files"], list):
                    res: List[Tuple[int, str, int]] = []
                    for fidx, fobj in enumerate(info_dict[b"files"]):
                        parts = [p.decode("utf-8", "ignore") for p in (fobj.get(b"path") or [])]
                        rel = f"{tname}/{'/'.join(parts)}" if tname else "/".join(parts)
                        res.append((fidx, rel, int(fobj.get(b"length", 0) or 0)))
                    return tname, res
                return tname, [(0, tname, int(info_dict.get(b"length", 0) or 0))]
            _, idx = _dec(idx)
    except Exception:
        return "", []
    return "", []


def _extract_torrent_root_name(raw: bytes) -> str:
    return _extract_torrent_files(raw)[0]


def _top_level(s: str, open_re: str, close_re: str) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    stack: List[Optional[int]] = []
    for m in re.finditer(open_re + "|" + close_re, s):
        tag = m.group(0)
        if re.match(open_re, tag):
            stack.append(m.end() if not stack else None)
        else:
            if stack:
                start = stack.pop()
                if start is not None:
                    out.append((start, m.start()))
    return out


def _detect_category(cat_html: str) -> str:
    low = (cat_html or "").lower()
    if "动漫" in cat_html or "animation" in low or "anime" in low:
        return "anime"
    if "电影" in cat_html or "movie" in low:
        return "movie"
    if "纪录片" in cat_html or "documentar" in low:
        return "doc"
    if "综艺" in cat_html or "tv shows" in low or "variety" in low:
        return "variety"
    return "tv"


def _parse_free_left_hours(desc: str) -> Optional[float]:
    m = re.search(r"剩余时间[：:]\s*(?:(\d+)\s*天)?\s*(?:(\d+)\s*时)?\s*(?:(\d+)\s*分)?", desc or "")
    if not m:
        return None
    days = int(m.group(1) or 0)
    hours = int(m.group(2) or 0)
    mins = int(m.group(3) or 0)
    if days == 0 and hours == 0 and mins == 0:
        return None
    return round(days * 24 + hours + mins / 60.0, 2)


def _classify_media(category: str, title: str, desc: str) -> str:
    if category == "anime":
        return "anime"
    if category == "movie":
        return "foreign"
    # 电视剧/综艺/纪录片: 根据描述中是否含国语/普通话/粤语及排除纯海外流媒体配音版区分国产剧
    has_cn_audio = bool(re.search(r"(?:^|\s)(?:国语|普通话|粤语)(?:\s|$)|国语中字|粤语中字", desc or ""))
    has_western_net = bool(re.search(r"\b(?:HMAX|HBO|BBC|HULU|PCOK|SHOWTIME|ATVP|AMZN)\b", title or "", re.I))
    if has_cn_audio and not has_western_net:
        return "domestic_tv"
    return "foreign"


def parse_episode_group(title: str, desc: str = "", category: str = "tv") -> Tuple[str, str, str, str]:
    """提取 (剧名, 年份, 季, 集键)"""
    t_str = title or ""
    ym = re.search(r"\b(19\d{2}|20\d{2})\b", t_str)
    year = ym.group(1) if ym else ""
    raw_name = (t_str[: ym.start()] if ym else t_str).strip()
    # 剥离可能出现在年份之前的季集/分辨率标记，避免污染剧名键
    name = re.sub(r"\b(?:S\d{1,2}(?:E\d{1,4})?|2160p|1080p|720p|4K)\b.*$", "", raw_name, flags=re.I).strip() or raw_name

    # SxxExx 单集与连集包：S01E04-S01E07 / S01E04-E07 / S01E04-07 / S01E04E05
    # 连集包必须返回集段键 E004-007，否则订阅进度/洗版分组会把整包当一集
    sm = re.search(
        r"\bS(\d{1,2})E(\d{1,4})(?:\s*[-~–—]\s*(?:S\d{1,2})?E?(\d{1,4})(?![0-9pPiI])|E(\d{1,4}))?\b",
        t_str,
        re.I,
    )
    if sm:
        ep_start = int(sm.group(2))
        ep_end_raw = sm.group(3) or sm.group(4)
        ep_end = int(ep_end_raw) if ep_end_raw else ep_start
        if ep_start < ep_end <= ep_start + 500:
            return name, year, "S" + sm.group(1).zfill(2), f"E{ep_start:03d}-{ep_end:03d}"
        return name, year, "S" + sm.group(1).zfill(2), "E" + sm.group(2).zfill(3)

    sm_s = re.search(r"\bS(\d{1,2})\b", t_str, re.I)
    sxx = "S" + sm_s.group(1).zfill(2) if sm_s else ("movie" if category == "movie" else "S01")

    # 标题中文连集：第09-10集 / 第9集-第10集；英文连集：E04-E07 / EP04-EP07
    tm_rng = re.search(r"第\s*(\d{1,4})\s*(?:集)?\s*[-~–—]\s*(?:第\s*)?(\d{1,4})\s*集", t_str) or re.search(
        r"\bEP(\d{1,4})\s*[-~–—]\s*EP(\d{1,4})\b|\bE(\d{1,4})\s*[-~–—]\s*E(\d{1,4})\b", t_str, re.I
    )
    if tm_rng:
        ep_start = int(tm_rng.group(1) or tm_rng.group(3))
        ep_end = int(tm_rng.group(2) or tm_rng.group(4))
        if ep_start < ep_end <= ep_start + 500:
            return name, year, sxx, f"E{ep_start:03d}-{ep_end:03d}"

    # 检查描述中的中文分集号（支持单集如 "第08集" 与连集如 "第07-08集"）
    dm = re.search(r"第\s*(\d{1,2})\s*季\s*第\s*(\d{1,4})(?:[-~](\d{1,4}))?\s*集", desc or "")
    if dm:
        ep_k = f"E{dm.group(2).zfill(3)}-{dm.group(3).zfill(3)}" if dm.group(3) else f"E{dm.group(2).zfill(3)}"
        return name, year, "S" + dm.group(1).zfill(2), ep_k

    dm_rng = re.search(r"(?:分集|\|)\s*[^|]*第\s*(\d{1,4})\s*[-~]\s*(\d{1,4})\s*集", desc or "")
    if dm_rng:
        return name, year, sxx, f"E{dm_rng.group(1).zfill(3)}-{dm_rng.group(2).zfill(3)}"

    dm_ep = re.search(r"分集[^|]*第\s*(\d{1,4})\s*集", desc or "") or re.search(r"\|\s*第\s*(\d{1,4})\s*集\s*\|", desc or "")
    if dm_ep and "全" not in (desc or ""):
        return name, year, sxx, "E" + dm_ep.group(1).zfill(3)

    if category == "movie":
        return name, year, "movie", "whole"
    return name, year, sxx, "whole"


def compute_group_key(title: str, desc: str = "", category: str = "tv") -> str:
    name, year, sxx, ekey = parse_episode_group(title, desc, category)
    norm = re.sub(r"[\W_]+", "", name).lower()
    return f"{norm}|{year}|{sxx}|{ekey}"


def score_candidate(title: str, size_bytes: int, media_class: str, domestic_prefer: str = "best") -> int:
    """对同组候选进行画质评分，分高者胜出"""
    low = (title or "").lower()
    score = 0

    is_2160 = bool(re.search(r"\b(2160p|4k|uhd)\b", low))
    is_1080 = bool(re.search(r"\b1080[pi]\b", low))
    is_720 = bool(re.search(r"\b720p\b", low))

    if media_class == "domestic_tv" and domestic_prefer == "1080p":
        if is_1080:
            score += 4000
        elif is_2160:
            score += 2000
        elif is_720:
            score += 500
    else:
        if is_2160:
            score += 4000
        elif is_1080:
            score += 2000
        elif is_720:
            score += 500

    if re.search(r"\b(dovi|dv|dolby\s*vision)\b", low):
        score += 450
    if re.search(r"hdr10\+", low):
        score += 380
    elif re.search(r"hdrvivid|hdr10|\bhdr\b", low):
        score += 300

    if "web-dl" in low or "webdl" in low:
        score += 400
    elif "remux" in low:
        score += 50
    elif re.search(r"blu-?ray", low):
        score += 150

    if "60fps" in low:
        score += 150
    if "hq" in low or "maxplus" in low:
        score += 80
    if "pure" in low:
        score -= 20  # Pure 无片头片尾版略低于完整版（或可按体积区分）

    size_gb = float(size_bytes or 0) / (1024 ** 3)
    score += min(int(size_gb * 10), 180)
    return score


def extract_quality_profile(
    label: str,
    size_bytes: int = 0,
    media_class: str = "foreign",
    domestic_prefer: str = "best",
    meta: Optional[Dict[str, Any]] = None,
) -> Tuple[Tuple[int, int, int, int], int, str]:
    """
    提取标准化的画质梯度四元组 ((res_tier, hdr_tier, src_tier, fps_tier), size_bytes, 可读标签)，
    用于在 RSS 候选与 Emya 已有库存之间做一致对比。
    """
    low = (label or "").lower()
    res_tier = 0
    res_lbl = ""

    is_2160 = bool(re.search(r"(?:^|[^0-9])(2160p|4k|uhd)(?:[^a-z0-9]|$)", low))
    is_1080 = bool(re.search(r"(?:^|[^0-9])1080[pi](?:[^a-z0-9]|$)", low))
    is_720 = bool(re.search(r"(?:^|[^0-9])720p(?:[^a-z0-9]|$)", low))

    hdr_tier = 0
    hdr_lbl = ""
    if re.search(r"(?:^|[^a-z])(dovi|dv|dolby\s*vision)(?:[^a-z]|$)", low):
        hdr_tier = 3
        hdr_lbl = "DV"
    elif re.search(r"hdr10\+", low):
        hdr_tier = 2
        hdr_lbl = "HDR10+"
    elif re.search(r"(?:^|[^a-z0-9])(hdrvivid|hdr10|hdr)(?:[^a-z0-9]|$)", low):
        hdr_tier = 1
        hdr_lbl = "HDR"

    fps_tier = 1 if "60fps" in low else 0

    # 补充来自 ffprobe file_matadata / MediaStreams 的分辨率与 HDR 信息
    if isinstance(meta, dict):
        streams = meta.get("streams") or meta.get("MediaStreams") or []
        for st in streams:
            if not isinstance(st, dict):
                continue
            stype = str(st.get("codec_type") or st.get("Type") or "").lower()
            if stype != "video":
                continue
            w = int(st.get("width") or st.get("Width") or 0)
            h = int(st.get("height") or st.get("Height") or 0)
            if not (is_2160 or is_1080 or is_720):
                if w >= 3200 or h >= 1800:
                    is_2160 = True
                elif w >= 1600 or h >= 900:
                    is_1080 = True
                elif w >= 1000 or h >= 600:
                    is_720 = True
            if hdr_tier == 0:
                ct = str(st.get("color_transfer") or st.get("ColorTransfer") or "").lower()
                vr = str(st.get("VideoRange") or st.get("VideoRangeType") or "").lower()
                if "dovi" in vr or "dolby" in vr:
                    hdr_tier = 3
                    hdr_lbl = "DV"
                elif "hdr10+" in vr:
                    hdr_tier = 2
                    hdr_lbl = "HDR10+"
                elif "hdr" in vr or ct in ("smpte2084", "arib-std-b67"):
                    hdr_tier = 1
                    hdr_lbl = "HDR"
            break

    if media_class == "domestic_tv" and domestic_prefer == "1080p":
        if is_1080:
            res_tier, res_lbl = 3, "1080p"
        elif is_2160:
            res_tier, res_lbl = 2, "2160p"
        elif is_720:
            res_tier, res_lbl = 1, "720p"
    else:
        if is_2160:
            res_tier, res_lbl = 3, "2160p"
        elif is_1080:
            res_tier, res_lbl = 2, "1080p"
        elif is_720:
            res_tier, res_lbl = 1, "720p"

    if "remux" in low:
        src_tier = 3
    elif re.search(r"blu-?ray", low):
        src_tier = 2
    else:
        src_tier = 1

    desc_lbl = "_".join([x for x in (res_lbl or "unknown", hdr_lbl) if x])
    return (res_tier, hdr_tier, src_tier, fps_tier), int(size_bytes or 0), desc_lbl


def emya_beats_or_equals(
    emya_prof: Tuple[Tuple[int, int, int, int], int, str],
    cand_prof: Tuple[Tuple[int, int, int, int], int, str],
    is_pack: bool = False,
    pack_ep_count: int = 1,
) -> bool:
    """比较 Emya 已有版本与新候选画质/体积，返回 True 表示已有同级或更优版本无需再洗/上传。"""
    e_tuple, e_size, e_lbl = emya_prof
    c_tuple, c_size, c_lbl = cand_prof
    c_cmp_size = (c_size / max(1, pack_ep_count)) if is_pack else c_size
    if e_tuple[0] > 0:
        if e_tuple >= c_tuple:
            return True
        if (
            e_lbl.startswith("2160p")
            and c_lbl.startswith("2160p")
            and e_tuple[2] >= c_tuple[2]
            and e_size > 0
            and c_cmp_size > 0
            and e_size >= c_cmp_size * 0.80
        ):
            return True
        if c_tuple[0] >= 3 and e_size > 0 and c_cmp_size > 0 and e_size >= c_cmp_size * 1.50:
            return True
        return False
    if e_size > 0 and c_cmp_size > 0:
        if c_tuple[0] >= 3:
            return e_size >= c_cmp_size * 0.80
        return e_size >= c_cmp_size * 0.90
    return False


def _parse_episode_span(ekey: str) -> Optional[Tuple[int, int]]:
    if not ekey or ekey == "whole":
        return None
    m = re.match(r"^E(\d+)(?:-(\d+))?$", ekey)
    if not m:
        return None
    a = int(m.group(1))
    b = int(m.group(2) or a)
    return (min(a, b), max(a, b))


def _split_group_key(gk: str) -> Tuple[str, bool, Optional[Tuple[int, int]]]:
    parts = (gk or "").split("|", 3)
    if len(parts) < 4:
        return gk or "", False, None
    ss_key = f"{parts[0]}|{parts[1]}|{parts[2]}"
    ekey = parts[3]
    return ss_key, (ekey == "whole"), _parse_episode_span(ekey)


def _span_covers(
    holder_whole: bool,
    holder_span: Optional[Tuple[int, int]],
    cand_whole: bool,
    cand_span: Optional[Tuple[int, int]],
) -> bool:
    if holder_whole:
        return True
    if cand_whole or holder_span is None or cand_span is None:
        return False
    return holder_span[0] <= cand_span[0] and holder_span[1] >= cand_span[1]


def _norm_title_cmp(s: str) -> str:
    return re.sub(r"[\W_]+", "", (s or "").lower())


def parse_list_page(html: str) -> List[Dict[str, Any]]:
    t0 = html.find('<table class="torrents"')
    if t0 < 0:
        return []
    tbl = html[t0 : t0 + 900000]
    items: List[Dict[str, Any]] = []
    for s, e in _top_level(tbl, r"<tr\b[^>]*>", r"</tr>"):
        row = tbl[s:e]
        if "details.php?id=" not in row or "download.php?id=" not in row:
            continue
        tm = re.search(r"details\.php\?id=(\d+)[^>]*><b>(.*?)</b>", row)
        if not tm:
            continue
        tds = _top_level(row, r"<td\b[^>]*>", r"</td>")
        if len(tds) < 6:
            continue
        title = _strip_tags(tm.group(2))
        cat_html = row[tds[0][0] : tds[0][1]]
        category = _detect_category(cat_html)
        desc = _strip_tags(row[tds[1][0] : tds[1][1]])

        td_time = row[tds[3][0] : tds[3][1]]
        pm = re.search(r'title="(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"', td_time)
        if not pm:
            continue
        pub = datetime.strptime(pm.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ8)
        # 防止站内时钟超前本地时钟导致时间差变负
        cur_now = now8()
        if pub > cur_now + timedelta(minutes=10):
            pub = cur_now

        sm = re.search(r"([\d.]+)\s*(TB|GB|MB)", _strip_tags(row[tds[4][0] : tds[4][1]]), re.I)
        if not sm:
            continue
        mult = {"TB": 1024 ** 4, "GB": 1024 ** 3, "MB": 1024 ** 2}[sm.group(2).upper()]
        size_bytes = int(float(sm.group(1)) * mult)

        sd_raw = _strip_tags(row[tds[5][0] : tds[5][1]]) if len(tds) > 5 else "0"
        lc_raw = _strip_tags(row[tds[6][0] : tds[6][1]]) if len(tds) > 6 else "0"
        sn_raw = _strip_tags(row[tds[7][0] : tds[7][1]]) if len(tds) > 7 else "0"
        seeders = int(re.sub(r"\D", "", sd_raw) or 0)
        leechers = int(re.sub(r"\D", "", lc_raw) or 0)
        snatched = int(re.sub(r"\D", "", sn_raw) or 0)

        free = 1 if 'class="pro_free"' in row else 0
        free2x = 1 if 'class="pro_free2up"' in row else 0
        free_left = _parse_free_left_hours(desc)
        media_class = _classify_media(category, title, desc)
        gk = compute_group_key(title, desc, category)

        items.append(
            {
                "id": int(tm.group(1)),
                "title": title,
                "size_bytes": size_bytes,
                "pub": pub,
                "free": max(free, free2x),
                "free2x": free2x,
                "seeders": seeders,
                "leechers": leechers,
                "snatched": snatched,
                "category": category,
                "media_class": media_class,
                "domestic": 1 if media_class == "domestic_tv" else 0,
                "group_key": gk,
                "desc_text": desc[:400],
                "free_left_hours": free_left,
            }
        )
    return items


class QbClient:
    """轻量 qBittorrent WebAPI 客户端（在容器内直连 rpc_url）"""

    def __init__(self, rpc_url: str, username: str, password: str, cache_dir: Path, site_base_url: str = ""):
        self.rpc_url = rpc_url.rstrip("/")
        self.username = username
        self.password = password
        self.cache_dir = cache_dir
        self.site_base_url = (site_base_url or "").rstrip("/")
        self.cj = http.cookiejar.CookieJar()
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))

    def post(self, path: str, data: Dict[str, Any]) -> str:
        body = urllib.parse.urlencode(data).encode()
        r = urllib.request.Request(
            self.rpc_url + path,
            data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        with self.op.open(r, timeout=25) as resp:
            return resp.read().decode("utf-8", "ignore")

    def get(self, path: str) -> str:
        with self.op.open(self.rpc_url + path, timeout=25) as resp:
            return resp.read().decode("utf-8", "ignore")

    def login(self) -> None:
        self.post("/auth/login", {"username": self.username, "password": self.password})

    def fetch_torrent(self, tid: int, passkey: str) -> bytes:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        f = self.cache_dir / f"{tid}.torrent"
        if f.exists() and f.stat().st_size > 0:
            return f.read_bytes()
        if not self.site_base_url:
            raise ValueError("未配置 [rss_picker] site_base_url，无法下载种子文件")
        req = urllib.request.Request(
            f"{self.site_base_url}/download.php?id={tid}&passkey={passkey}",
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
        if raw.startswith(b"d"):
            f.write_bytes(raw)
        return raw

    def set_file_priority(self, h: str, indices: List[int], priority: int = 0) -> None:
        if not h or not indices:
            return
        try:
            self.post("/torrents/filePrio", {
                "hash": h,
                "id": "|".join(str(i) for i in indices),
                "priority": str(int(priority)),
            })
        except Exception as e:
            logger.warning(f"[rss_picker] 设置文件优先级失败 ({h[:8]}): {e}")

    def start_torrent(self, h: str) -> None:
        if not h:
            return
        for ep in ("/torrents/start", "/torrents/resume"):
            try:
                self.post(ep, {"hashes": h})
                return
            except Exception:
                continue

    def add_torrent(self, tid: int, passkey: str, tags: List[str], savepath: str, stopped: bool = False) -> Tuple[Optional[str], str]:
        raw = self.fetch_torrent(tid, passkey)
        if not raw or not raw.startswith(b"d"):
            return None, "FAIL: invalid torrent bytes"

        before = {str(t.get("hash") or "").lower() for t in self.all_torrents() if t.get("hash")}
        boundary = "----picker" + hashlib.md5(f"{tid}{time.time()}".encode()).hexdigest()
        parts: List[bytes] = []

        def field(name: str, val: str) -> None:
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{val}\r\n'.encode()
            )

        field("savepath", savepath)
        field("autoTMM", "false")
        if stopped:
            field("stopped", "true")
            field("paused", "true")
        if tags:
            field("tags", ",".join(tags))
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="torrents"; filename="{tid}.torrent"\r\n'
            f"Content-Type: application/x-bittorrent\r\n\r\n".encode()
        )
        parts.append(raw)
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        r = urllib.request.Request(
            self.rpc_url + "/torrents/add",
            data=b"".join(parts),
            headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
        )
        try:
            with self.op.open(r, timeout=60) as resp:
                st = resp.read().decode("utf-8", "ignore")
        except urllib.error.HTTPError as e:
            body_err = ""
            try:
                body_err = e.read().decode("utf-8", "ignore")
            except Exception:
                pass
            return None, f"FAIL: HTTP {e.code} {body_err[:100]}"
        except Exception as e:
            return None, f"FAIL: {e}"

        if 'failure_count":1' in st:
            return None, st[:120]

        h = None
        try:
            ids = json.loads(st).get("added_torrent_ids") or []
            if ids:
                h = ids[0].lower()
        except Exception:
            pass

        if not h:
            time.sleep(2.0)
            for t in self.all_torrents():
                th = str(t.get("hash") or "").lower()
                if th and th not in before:
                    h = th
                    break

        if h and tags:
            self.add_tags(h, tags)
        return h, st

    def all_torrents(self) -> List[Dict[str, Any]]:
        try:
            return json.loads(self.get("/torrents/info"))
        except Exception as e:
            logger.error(f"[rss_picker] qB torrents/info 失败: {e}")
            return []

    def add_tags(self, h: str, tags: List[str]) -> str:
        return self.post("/torrents/addTags", {"hashes": h, "tags": ",".join(tags)})

    def remove_tags(self, h: str, tags: List[str]) -> str:
        return self.post("/torrents/removeTags", {"hashes": h, "tags": ",".join(tags)})

    def torrent_files(self, h: str) -> List[Dict[str, Any]]:
        try:
            return json.loads(self.get(f"/torrents/files?hash={urllib.parse.quote(h)}"))
        except Exception as e:
            logger.warning(f"[rss_picker] qB torrents/files 失败 ({h[:8]}): {e}")
            return []

    def delete_torrents(self, hashes: List[str], delete_files: bool = True) -> str:
        if not hashes:
            return ""
        return self.post(
            "/torrents/delete",
            {"hashes": "|".join(hashes), "deleteFiles": "true" if delete_files else "false"},
        )


def _parse_qb_tags(t: Dict[str, Any]) -> List[str]:
    rt = t.get("tags") or ""
    if isinstance(rt, str):
        return [x.strip() for x in rt.split(",") if x.strip()]
    return [str(x).strip() for x in rt if str(x).strip()]


def _torrent_actual_bytes(t: Dict[str, Any]) -> int:
    """计算单个种子当前实际已下载占用的字节数（未下载完成部分不提前计入池占用）"""
    prog = float(t.get("progress", 0) or 0)
    size = int(t.get("size", 0) or 0)
    if prog >= 1.0:
        return size
    comp = t.get("completed")
    if comp is not None:
        return max(0, min(size, int(comp)))
    return max(0, int(size * max(0.0, prog)))


class RssPickerService:
    """集成到 Video Organizer 的 RSS 订阅与对比延迟缓冲池服务"""

    def __init__(self, config: Dict[str, Any], video_handler: Optional[Any] = None):
        self.video_handler = video_handler
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._run_lock = threading.Lock()
        self._last_run_at: Optional[str] = None
        self._last_summary: Dict[str, Any] = {}
        self._history: List[Dict[str, Any]] = []
        self._yun139_fallback_client: Optional[Any] = None
        self._yun139_fallback_fp: str = ""
        self._tmdb_fallback_client: Optional[Any] = None
        self._tmdb_fallback_fp: str = ""
        self._emya_api_uid_cache: Optional[Tuple[str, float]] = None
        self._emya_db_conn: Optional[Any] = None
        self._emya_db_fp: str = ""

        # 确定持久化目录（优先 /app/data/rss_picker）
        data_root = Path("/app/data") if Path("/app/data").exists() else Path("data")
        self.data_dir = data_root / "rss_picker"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "rss_picker.db"
        self.cookie_file = self.data_dir / "cookie.txt"
        self.cache_dir = self.data_dir / "cache"

        self.apply_config(config)
        self._init_db()

    def apply_config(self, config: Dict[str, Any]) -> None:
        self.full_config = config or {}
        cfg = dict((config or {}).get("rss_picker") or {})
        self.enabled = str(cfg.get("enabled", False)).lower() == "true"
        self.dry_run = str(cfg.get("dry_run", False)).lower() == "true"
        self.poll_interval_min = max(1, int(float(cfg.get("poll_interval_min", 10) or 10)))
        self.pages = max(1, int(float(cfg.get("pages", 6) or 6)))
        raw_pre = cfg.get("pre_compare_wait_hours", 0.5)
        self.pre_compare_wait_hours = max(0.0, float(0.5 if raw_pre is None or raw_pre == "" else raw_pre))
        self.compare_window_hours = float(cfg.get("compare_window_hours", 6.0) or 6.0)
        self.max_torrent_size_gb = float(cfg.get("max_torrent_size_gb", 15.0) or 15.0)
        raw_tv_max = cfg.get("max_tv_size_gb", 35.0)
        self.max_tv_size_gb = float(35.0 if raw_tv_max is None or raw_tv_max == "" else raw_tv_max)
        raw_mweb = cfg.get("max_movie_webdl_gb", 20.0)
        self.max_movie_webdl_gb = float(20.0 if raw_mweb is None or raw_mweb == "" else raw_mweb)
        self.exclude_bad_formats = str(cfg.get("exclude_bad_formats", True)).lower() != "false"
        raw_min_free = cfg.get("min_free_left_hours", 0.5)
        self.min_free_left_hours = max(0.0, float(0.5 if raw_min_free is None or raw_min_free == "" else raw_min_free))
        raw_part_max = cfg.get("max_partial_pack_gb", 150.0)
        self.max_partial_pack_gb = max(0.0, float(150.0 if raw_part_max is None or raw_part_max == "" else raw_part_max))
        raw_solo_h = cfg.get("solo_excluded_delay_hours", 12.0)
        self.solo_excluded_delay_hours = max(0.0, float(12.0 if raw_solo_h is None or raw_solo_h == "" else raw_solo_h))
        self.min_seeders = int(float(cfg.get("min_seeders", 1) or 1))
        self.exclude_groups = [
            x.strip() for x in str(cfg.get("exclude_groups", "") or "").split(",") if x.strip()
        ]
        self.pool_cap_gb = float(cfg.get("pool_cap_gb", 100.0) or 100.0)
        self.disk_reserve_gb = float(cfg.get("disk_reserve_gb", 15.0) or 15.0)
        self.daily_download_budget_gb = float(cfg.get("daily_download_budget_gb", 500.0) or 500.0)
        self.domestic_prefer = str(cfg.get("domestic_prefer", "best") or "best").strip().lower()
        raw_ddelay = cfg.get("domestic_delay_hours", 0.0)
        self.domestic_delay_hours = max(0.0, float(0.0 if raw_ddelay is None or raw_ddelay == "" else raw_ddelay))
        raw_fdelay = cfg.get("foreign_delay_hours", 0.0)
        self.foreign_delay_hours = max(0.0, float(0.0 if raw_fdelay is None or raw_fdelay == "" else raw_fdelay))
        raw_probe_h = cfg.get("rapid_probe_interval_hours", 3.0)
        self.rapid_probe_interval_hours = max(0.0, float(3.0 if raw_probe_h is None or raw_probe_h == "" else raw_probe_h))
        raw_max_probes = cfg.get("rapid_pressure_max_probes", 4)
        self.rapid_pressure_max_probes = max(0, int(float(4 if raw_max_probes is None or raw_max_probes == "" else raw_max_probes)))
        raw_hwm = cfg.get("pool_high_watermark_pct", 85.0)
        self.pool_high_watermark_pct = max(50.0, min(95.0, float(85.0 if raw_hwm is None or raw_hwm == "" else raw_hwm)))
        raw_min_rw = cfg.get("min_rapid_wait_hours", 3.0)
        self.min_rapid_wait_hours = max(0.0, float(3.0 if raw_min_rw is None or raw_min_rw == "" else raw_min_rw))
        raw_cmp_pct = cfg.get("comparing_pool_max_pct", 60.0)
        self.comparing_pool_max_pct = max(30.0, min(95.0, float(60.0 if raw_cmp_pct is None or raw_cmp_pct == "" else raw_cmp_pct)))
        raw_seed_h = cfg.get("min_seed_hours", 0.0)
        self.min_seed_hours = max(0.0, float(0.0 if raw_seed_h is None or raw_seed_h == "" else raw_seed_h))
        self.foreign_hot_min_snatched = max(1, int(float(cfg.get("foreign_hot_min_snatched", 5) or 5)))
        raw_hot_h = cfg.get("foreign_hot_delay_hours", 12.0)
        self.foreign_hot_delay_hours = max(0.0, float(12.0 if raw_hot_h is None or raw_hot_h == "" else raw_hot_h))
        raw_exp_h = cfg.get("pending_expire_hours", 48.0)
        self.pending_expire_hours = max(0.0, float(48.0 if raw_exp_h is None or raw_exp_h == "" else raw_exp_h))
        self.emya_dedup_enabled = str(cfg.get("emya_dedup_enabled", True)).lower() != "false"
        self.emya_api_url = str(cfg.get("emya_api_url", "") or "").strip().rstrip("/")
        self.emya_api_key = str(cfg.get("emya_api_key", "") or "").strip()
        self.stall_abort_hours = float(cfg.get("stall_abort_hours", 1.5) or 1.5)
        self.min_dl_speed_kbps = float(cfg.get("min_dl_speed_kbps", 100.0) or 100.0)
        self.save_path = str(cfg.get("save_path", "/downloads/rss_pool") or "/downloads/rss_pool").rstrip("/")
        self.site_base_url = str(cfg.get("site_base_url", "") or "").strip().rstrip("/")
        self.passkey = str(cfg.get("passkey", "") or "").strip()
        self.cookie_inline = str(cfg.get("cookie", "") or "").strip()

        # 读取 qBittorrent 连接配置
        qb_cfg = dict((config or {}).get("downloader.qbittorrent") or {})
        if not qb_cfg:
            for d in (config or {}).get("downloaders") or []:
                if str(d.get("type", "")).lower() == "qbittorrent":
                    qb_cfg = dict(d)
                    break
        self.qb_rpc_url = str(qb_cfg.get("rpc_url") or "http://127.0.0.1:8080/api/v2")
        self.qb_user = str(qb_cfg.get("username", "admin"))
        self.qb_pass = str(qb_cfg.get("password", ""))
        pm = qb_cfg.get("path_mappings") or {}
        if isinstance(pm, str):
            parsed_pm: Dict[str, str] = {}
            for pair in pm.split(","):
                if ":" in pair:
                    k, v = pair.split(":", 1)
                    if k.strip() and v.strip():
                        parsed_pm[k.strip()] = v.strip()
            self.path_mappings = parsed_pm
        elif isinstance(pm, dict):
            self.path_mappings = {str(k).strip(): str(v).strip() for k, v in pm.items() if str(k).strip()}
        else:
            self.path_mappings = {}

    def get_cookie(self) -> str:
        if self.cookie_inline:
            return self.cookie_inline
        if self.cookie_file.exists():
            return self.cookie_file.read_text(encoding="utf-8", errors="ignore").strip()
        return ""

    def set_cookie(self, cookie_str: str) -> None:
        self.cookie_file.write_text(cookie_str.strip(), encoding="utf-8")
        try:
            os.chmod(self.cookie_file, 0o600)
        except OSError:
            pass

    @contextmanager
    def _connect_db(self):
        """短连接上下文：退出时 commit/rollback 并关闭连接。

        sqlite3.Connection 自身的上下文管理器只做事务提交/回滚、不关闭连接，
        长驻轮询进程若直接 `with sqlite3.connect(...)` 会逐轮泄漏连接
        （Windows 上还会锁住数据文件无法删除）。
        """
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect_db() as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS candidates(
                torrent_id INTEGER PRIMARY KEY,
                title TEXT,
                size_bytes INTEGER,
                free INT,
                free2x INT,
                snatched INT,
                pub_time TEXT,
                group_key TEXT,
                verdict TEXT DEFAULT 'pending',
                reason TEXT,
                decided_at TEXT,
                qb_hash TEXT,
                domestic INT DEFAULT 0,
                media_class TEXT DEFAULT 'foreign',
                seeders INT DEFAULT 0,
                category TEXT DEFAULT 'tv',
                desc_text TEXT DEFAULT '',
                free_left_hours REAL,
                first_seen_at TEXT,
                quality_score INT DEFAULT 0
            )"""
            )
            _ensure_ledger_schema(db)
            db.execute(
                """CREATE TABLE IF NOT EXISTS locked_groups(
                group_key TEXT PRIMARY KEY,
                winner_id INTEGER,
                winner_title TEXT,
                media_class TEXT,
                locked_at TEXT
            )"""
            )
            # 兼容升级旧库字段
            cols = {r[1] for r in db.execute("PRAGMA table_info(candidates)").fetchall()}
            migrations = {
                "domestic": "INT DEFAULT 0",
                "media_class": "TEXT DEFAULT 'foreign'",
                "seeders": "INT DEFAULT 0",
                "category": "TEXT DEFAULT 'tv'",
                "desc_text": "TEXT DEFAULT ''",
                "free_left_hours": "REAL",
                "first_seen_at": "TEXT",
                "quality_score": "INT DEFAULT 0",
                "probe_count": "INT DEFAULT 0",
                "last_probe_at": "TEXT",
                "last_probe_result": "TEXT",
                "next_probe_ts": "REAL DEFAULT 0",
                "free_until_ts": "REAL DEFAULT 0",
            }
            for col, typ in migrations.items():
                if col not in cols:
                    db.execute(f"ALTER TABLE candidates ADD COLUMN {col} {typ}")
            db.execute(
                """CREATE TABLE IF NOT EXISTS file_hashes(
                file_path TEXT PRIMARY KEY,
                file_size INTEGER,
                mtime_ns INTEGER,
                sha256 TEXT,
                rapid_hit INT DEFAULT 0,
                updated_at TEXT
            )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS tmdb_cache(
                cache_key TEXT PRIMARY KEY,
                tmdb_id TEXT,
                matched_title TEXT,
                orig_title TEXT,
                season_ep_count INT DEFAULT 0,
                updated_at TEXT
            )"""
            )
            from .subscriptions import init_subscription_tables
            init_subscription_tables(db)
            db.commit()

    def _size_cap_bytes_for_category(self, category: Optional[str], title: str = "", missing_in_emya: bool = False) -> int:
        cat = str(category or "tv").strip().lower()
        if cat == "movie":
            low_t = (title or "").lower()
            if ("web-dl" in low_t or "webdl" in low_t) and self.max_movie_webdl_gb > 0:
                cap_gb = max(self.max_torrent_size_gb, self.max_movie_webdl_gb)
                if missing_in_emya:
                    cap_gb += 5.0
            else:
                cap_gb = self.max_torrent_size_gb
        elif self.max_tv_size_gb <= 0:
            cap_gb = self.max_torrent_size_gb
        else:
            cap_gb = max(self.max_torrent_size_gb, self.max_tv_size_gb)
            if missing_in_emya:
                cap_gb += 10.0
        return int(max(0.0, cap_gb) * (1024 ** 3))

    def _disk_free_gb(self) -> float:
        for p in ("/qb-downloads", "/downloads", "/"):
            if os.path.exists(p):
                st = os.statvfs(p)
                return st.f_bavail * st.f_frsize / (1024 ** 3)
        return 0.0

    def _make_qb(self) -> QbClient:
        qb = QbClient(self.qb_rpc_url, self.qb_user, self.qb_pass, self.cache_dir, site_base_url=self.site_base_url)
        qb.login()
        return qb

    def _is_pool_torrent(self, t: Dict[str, Any]) -> bool:
        tags = _parse_qb_tags(t)
        if "picker-manual" in tags:
            return False
        if "picker" in tags or any(x.startswith("picker-") for x in tags):
            return True
        sp = str(t.get("save_path") or "").rstrip("/")
        return sp == self.save_path or sp.startswith(self.save_path + "/")

    def start(self) -> bool:
        if not self.enabled:
            logger.info("[rss_picker] 未启用，跳过后台自动调度（可在 Web 端启用或手动触发）")
            return False
        if self._thread and self._thread.is_alive():
            return True
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="RssPickerScheduler", daemon=True)
        self._thread.start()
        logger.info(f"[rss_picker] 后台调度器已启动，轮询间隔 {self.poll_interval_min} 分钟")
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    def _loop(self) -> None:
        # 启动后延迟 8 秒跑首轮，避免抢占主启动 I/O
        if self._stop_event.wait(8):
            return
        while not self._stop_event.is_set():
            if self.enabled:
                try:
                    self.run_cycle(reason="schedule")
                except Exception as e:
                    logger.exception(f"[rss_picker] 周期运行异常: {e}")
            wait_secs = max(60, self.poll_interval_min * 60)
            if self._stop_event.wait(wait_secs):
                break

    def _fetch_pages(self) -> Optional[List[Dict[str, Any]]]:
        if not self.site_base_url:
            logger.warning("[rss_picker] 未配置站点地址 site_base_url，跳过抓取")
            return None
        cookie = self.get_cookie()
        if not cookie:
            logger.warning("[rss_picker] 未配置站点 Cookie，跳过抓取")
            return None
        opener = urllib.request.build_opener()
        items: List[Dict[str, Any]] = []
        for page in range(self.pages):
            req = urllib.request.Request(
                f"{self.site_base_url}/torrents.php?page={page}",
                headers={
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
                    "Cookie": cookie,
                },
            )
            try:
                with opener.open(req, timeout=25) as resp:
                    html = resp.read().decode("utf-8", "ignore")
            except Exception as e:
                logger.error(f"[rss_picker] 抓取列表第 {page} 页失败: {e}")
                return None
            if "login.php?returnto" in html or "takelogin" in html:
                logger.warning("[rss_picker] 站点 Cookie 已失效，请更新 Cookie")
                return None
            items.extend(parse_list_page(html))
            time.sleep(0.35)
        return items

    def run_cycle(self, reason: str = "manual") -> Dict[str, Any]:
        if not self._run_lock.acquire(blocking=False):
            return {"success": False, "skipped": True, "message": "正在执行中，请稍候"}
        started_at = now8()
        summary: Dict[str, Any] = {
            "reason": reason,
            "started_at": started_at.isoformat(),
            "polled": 0,
            "new_candidates": 0,
            "admitted": 0,
            "eliminated": 0,
            "winners": 0,
            "probed": 0,
            "probe_hits": 0,
            "emya_skipped": 0,
            "woken": 0,
            "evicted": 0,
            "stalled_aborted": 0,
            "seed_completed": 0,
            "pending_expired": 0,
            "pre_compare_waiting": 0,
            "sub_matched": 0,
            "sub_admitted": 0,
            "errors": [],
        }
        try:
            qb = self._make_qb()
            with self._connect_db() as db:
                all_qb = qb.all_torrents()
                pool_torrents = [t for t in all_qb if self._is_pool_torrent(t)]
                qb_by_hash = {t["hash"].lower(): t for t in pool_torrents if t.get("hash")}

                # 1. 同步已完成/已移除状态 + 自动修复缺失标签
                active_rows = db.execute(
                    "SELECT torrent_id, qb_hash, verdict, media_class, domestic FROM candidates WHERE qb_hash IS NOT NULL AND verdict IN ('admitted','comparing','rapid_wait','ready','seeding')"
                ).fetchall()
                for row in active_rows:
                    h = str(row["qb_hash"]).lower()
                    qt = qb_by_hash.get(h)
                    if not qt:
                        db.execute(
                            "UPDATE candidates SET verdict='done', reason='qb_removed' WHERE torrent_id=?",
                            (row["torrent_id"],),
                        )
                        continue
                    cur_tags = set(_parse_qb_tags(qt))
                    need_tags = []
                    if "picker" not in cur_tags:
                        need_tags.append("picker")
                    if row["verdict"] in ("admitted", "comparing") and "picker-hold" not in cur_tags:
                        need_tags.append("picker-hold")
                    if need_tags:
                        qb.add_tags(qt["hash"], need_tags)
                # 对无明确阶段标签的存量池内种子补打 picker,picker-hold，防止未对比前被抢跑上传；并清理已满保种时长的 picker-seeding
                now_seed_ts = time.time()
                for qt in list(pool_torrents):
                    cur_tags = set(_parse_qb_tags(qt))
                    if "picker-seeding" in cur_tags:
                        base_ts = float(qt.get("completion_on") or qt.get("added_on") or 0)
                        seed_age_h = ((now_seed_ts - base_ts) / 3600.0) if base_ts > 0 else self.min_seed_hours
                        if self.min_seed_hours <= 0 or seed_age_h >= self.min_seed_hours:
                            h_low = qt["hash"].lower()
                            qb.delete_torrents([qt["hash"]], delete_files=True)
                            qb_by_hash.pop(h_low, None)
                            pool_torrents = [x for x in pool_torrents if x.get("hash", "").lower() != h_low]
                            db.execute(
                                "UPDATE candidates SET verdict='done', reason='seed_completed', decided_at=? WHERE LOWER(qb_hash)=?",
                                (now8().isoformat(), h_low),
                            )
                            summary["seed_completed"] += 1
                            logger.info(f"[rss_picker] 保种达标 ({seed_age_h:.1f}h >= {self.min_seed_hours:.1f}h)，自动删种释空: {qt.get('name', '')[:45]}")
                        continue
                    has_stage = ("picker-hold" in cur_tags) or ("picker-ready" in cur_tags) or any(x.startswith("picker-wait-") for x in cur_tags)
                    if not has_stage:
                        qb.add_tags(qt["hash"], ["picker", "picker-hold"])
                from .subscriptions import sync_subscription_hit_statuses
                sync_subscription_hit_statuses(db, qb_by_hash)
                db.commit()

                # 2. 免费期过期 + 龟速/死种清理：避免产生非免费流量或长期卡死缓冲池
                free_until_map = {
                    str(r[0]).lower(): float(r[1] or 0)
                    for r in db.execute(
                        "SELECT qb_hash, free_until_ts FROM candidates WHERE qb_hash IS NOT NULL AND COALESCE(free_until_ts,0) > 0"
                    ).fetchall()
                }
                now_ts_chk = time.time()
                min_bps = max(1024, int(self.min_dl_speed_kbps * 1024))
                for t in list(pool_torrents):
                    prog = float(t.get("progress", 0) or 0)
                    if prog >= 1.0:
                        continue
                    h_chk = t["hash"].lower()
                    f_until = free_until_map.get(h_chk, 0.0)
                    if f_until > 0 and now_ts_chk > f_until:
                        qb.delete_torrents([t["hash"]], delete_files=True)
                        db.execute(
                            "UPDATE candidates SET verdict='skip', reason='free_expired_abort', free=0, decided_at=? WHERE LOWER(qb_hash)=?",
                            (now8().isoformat(), h_chk),
                        )
                        qb_by_hash.pop(h_chk, None)
                        self._reopen_siblings_for_aborted_hash(db, qb_by_hash, h_chk)
                        summary["stalled_aborted"] += 1
                        logger.info(f"[rss_picker] 免费期已到期，中止未完成下载止损 ({prog:.1%}): {t.get('name', '')[:50]}")
                        continue
                    if t.get("state") in ("queuedDL", "checkingDL", "checkingUP", "allocating", "checkingResumeData"):
                        continue
                    time_act = float(t.get("time_active", 0) or 0)
                    dl_speed = int(t.get("dlspeed", 0) or 0)
                    downloaded = float(t.get("downloaded", 0) or 0)
                    avg_bps = (downloaded / time_act) if time_act > 0 else float(dl_speed)
                    seeds = int(t.get("num_seeds", 0) or 0)
                    is_dead_no_seed = (time_act >= 1800 and seeds == 0 and dl_speed < 1024 and prog < 0.01)
                    is_too_slow = (time_act >= self.stall_abort_hours * 3600 and dl_speed < min_bps and avg_bps < min_bps)
                    if is_dead_no_seed or is_too_slow:
                        h = t["hash"].lower()
                        qb.delete_torrents([t["hash"]], delete_files=True)
                        db.execute(
                            "UPDATE candidates SET verdict='stalled', reason=?, decided_at=? WHERE LOWER(qb_hash)=?",
                            ("no_seed_abort" if is_dead_no_seed else "slow_speed_abort", now8().isoformat(), h),
                        )
                        qb_by_hash.pop(h, None)
                        self._reopen_siblings_for_aborted_hash(db, qb_by_hash, h)
                        summary["stalled_aborted"] += 1
                        logger.info(
                            f"[rss_picker] 清理龟速/死种 ({dl_speed/1024:.1f}KB/s, 活跃 {time_act/60:.0f}m, {prog:.1%}): {t.get('name', '')[:50]}"
                        )
                pool_torrents = list(qb_by_hash.values())
                db.commit()

                # 3. 抓取列表页入库新候选
                fetched = self._fetch_pages()
                polled_free_ids = None
                if fetched is not None:
                    summary["polled"] = len(fetched)
                    polled_free_ids = {int(it["id"]) for it in fetched if it.get("free")}
                    existing = {
                        r[0]: (r[1], r[2] or "")
                        for r in db.execute("SELECT torrent_id, verdict, reason FROM candidates").fetchall()
                    }
                    cur_iso = now8().isoformat()
                    now_poll_ts = time.time()
                    for it in fetched:
                        sc = score_candidate(it["title"], it["size_bytes"], it["media_class"], self.domestic_prefer)
                        fl_h = it["free_left_hours"]
                        f_until_ts = (now_poll_ts + float(fl_h) * 3600.0) if (it["free"] and fl_h is not None) else 0.0
                        if it["id"] in existing:
                            ex_verdict, ex_reason = existing[it["id"]]
                            if ex_verdict == "pending" and not it["free"]:
                                db.execute(
                                    "UPDATE candidates SET verdict='skip', reason='not_free', free=0, free_left_hours=?, free_until_ts=0, decided_at=? WHERE torrent_id=?",
                                    (fl_h, cur_iso, it["id"]),
                                )
                                continue
                            # 放宽体积/重免复活：若列表页仍在线且恢复免费或符合上限，则自动重开待审
                            reopen_oversize = (
                                ex_verdict == "skip"
                                and ex_reason == "oversize"
                                and bool(it["free"])
                                and (
                                    int(it["size_bytes"] or 0) <= self._size_cap_bytes_for_category(it["category"], it["title"], missing_in_emya=True)
                                    or (it["category"] != "movie" and self.max_partial_pack_gb > 0 and int(it["size_bytes"] or 0) <= int(self.max_partial_pack_gb * (1024 ** 3)))
                                )
                            )
                            reopen_refree = (
                                ex_verdict == "skip"
                                and ex_reason in ("not_free", "free_expiring", "free_expired_abort")
                                and bool(it["free"])
                            )
                            reopen_flag = reopen_oversize or reopen_refree
                            if ex_verdict == "pending" or reopen_flag:
                                db.execute(
                                    "UPDATE candidates SET verdict='pending', reason=CASE WHEN ? THEN '' ELSE reason END, seeders=?, snatched=?, free=?, free_left_hours=?, free_until_ts=?, group_key=?, media_class=?, domestic=?, category=?, desc_text=?, quality_score=? WHERE torrent_id=?",
                                    (
                                        1 if reopen_flag else 0,
                                        it["seeders"], it["snatched"], it["free"], fl_h, f_until_ts,
                                        it["group_key"], it["media_class"], it["domestic"], it["category"],
                                        it["desc_text"], sc, it["id"],
                                    ),
                                )
                            else:
                                db.execute(
                                    "UPDATE candidates SET seeders=?, snatched=?, free=?, free_left_hours=?, free_until_ts=? WHERE torrent_id=?",
                                    (it["seeders"], it["snatched"], it["free"], fl_h, f_until_ts, it["id"]),
                                )
                            continue
                        db.execute(
                            """INSERT OR IGNORE INTO candidates
                            (torrent_id,title,size_bytes,free,free2x,snatched,pub_time,group_key,verdict,domestic,media_class,seeders,category,desc_text,free_left_hours,free_until_ts,first_seen_at,quality_score)
                            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (
                                it["id"], it["title"], it["size_bytes"], it["free"], it["free2x"],
                                it["snatched"], it["pub"].isoformat(), it["group_key"], "pending",
                                it["domestic"], it["media_class"], it["seeders"], it["category"],
                                it["desc_text"], fl_h, f_until_ts, cur_iso, sc,
                            ),
                        )
                        summary["new_candidates"] += 1
                    db.commit()
                else:
                    summary["errors"].append("抓取站点列表失败或Cookie未配置")

                # 3.1 手动订阅系统：列表页匹配 + 站点主动搜种（命中即直传/国产剧洗码）
                from .subscriptions import run_subscriptions_cycle
                sub_res = run_subscriptions_cycle(
                    self, qb, db, qb_by_hash, polled_items=fetched
                )
                summary["sub_matched"] = int(sub_res.get("matched", 0) or 0)
                summary["sub_admitted"] = int(sub_res.get("admitted", 0) or 0)

                # 2.5 下载中的 comparing 种子实时重查 Emya，已有同级/优版立即中止下载止损
                self._abort_downloading_emya_dups(qb, db, qb_by_hash, summary)

                # 3.5 自动清理超时未入池的陈旧 pending 候选
                self._expire_old_pending(db, summary)

                # 4. 对比窗口裁决：到期的 comparing 分组选出唯一冠军、淘汰其余版本
                self._run_comparisons(qb, db, qb_by_hash, summary)
                self._reconcile_orphan_hold_torrents(qb, db, qb_by_hash, summary)
                pool_torrents = list(qb_by_hash.values())

                # 5. 唤醒已到延迟期的 rapid_wait 种子
                self._wake_expired(qb, db, pool_torrents, summary)

                # 6. 立即接纳新候选进 100GB 对比池（先下载后对比）
                if not self.dry_run:
                    self._admit_candidates(qb, db, qb_by_hash, summary, polled_free_ids=polled_free_ids)

            self._last_run_at = now8().isoformat()
            self._last_summary = summary
            self._history.insert(0, summary)
            self._history = self._history[:_HISTORY_LIMIT]
            return {"success": True, "summary": summary}
        except Exception as e:
            logger.exception(f"[rss_picker] 执行周期失败: {e}")
            summary["errors"].append(str(e))
            return {"success": False, "summary": summary, "message": str(e)}
        finally:
            self._run_lock.release()

    def _abort_downloading_emya_dups(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        qb_by_hash: Dict[str, Dict[str, Any]],
        summary: Dict[str, Any],
    ) -> None:
        if not self.emya_dedup_enabled:
            return
        rows = db.execute(
            "SELECT torrent_id, qb_hash, title, desc_text, category, media_class, size_bytes FROM candidates WHERE verdict IN ('comparing','admitted') AND qb_hash IS NOT NULL"
        ).fetchall()
        cur_iso = now8().isoformat()
        changed = False
        for r in rows:
            h_low = str(r["qb_hash"]).lower()
            qt = qb_by_hash.get(h_low)
            if not qt or float(qt.get("progress", 0) or 0) >= 1.0:
                continue
            emya_chk = self._check_emya_library(
                db,
                title=r["title"] or qt.get("name", ""),
                desc=r["desc_text"] or "",
                category=r["category"] or "tv",
                media_class=r["media_class"] or "foreign",
                size_bytes=int(r["size_bytes"] or qt.get("size") or 0),
                qb_name=qt.get("name", ""),
            )
            if emya_chk.get("skip"):
                qb.delete_torrents([qt["hash"]], delete_files=True)
                qb_by_hash.pop(h_low, None)
                db.execute(
                    "UPDATE candidates SET verdict='eliminated', reason=?, decided_at=? WHERE torrent_id=?",
                    (f"emya_better:{emya_chk.get('detail') or ''}", cur_iso, r["torrent_id"]),
                )
                summary["eliminated"] += 1
                summary["emya_skipped"] += 1
                changed = True
                logger.info(
                    f"[rss_picker] 下载中检测到 Emya 已有优版 ({emya_chk.get('detail')})，中止下载止损: {(r['title'] or '')[:50]}"
                )
        if changed:
            db.commit()

    def _expire_old_pending(self, db: sqlite3.Connection, summary: Dict[str, Any]) -> None:
        if self.pending_expire_hours <= 0:
            return
        cur_dt = now8()
        cur_iso = cur_dt.isoformat()
        rows = db.execute("SELECT torrent_id, first_seen_at, pub_time FROM candidates WHERE verdict='pending'").fetchall()
        exp_ids = []
        for r in rows:
            ts_str = r["first_seen_at"] or r["pub_time"]
            if not ts_str:
                continue
            try:
                dt = datetime.fromisoformat(ts_str)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=TZ8)
                if (cur_dt - dt).total_seconds() / 3600.0 >= self.pending_expire_hours:
                    exp_ids.append(r["torrent_id"])
            except Exception:
                continue
        if exp_ids:
            for tid in exp_ids:
                db.execute(
                    "UPDATE candidates SET verdict='skip', reason='pending_expired', decided_at=? WHERE torrent_id=?",
                    (cur_iso, tid),
                )
            db.commit()
            summary["pending_expired"] += len(exp_ids)
            logger.info(f"[rss_picker] 已自动归档过期未入池候选 {len(exp_ids)} 条 (>= {self.pending_expire_hours:.0f}h)")

    def _run_comparisons(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        qb_by_hash: Dict[str, Dict[str, Any]],
        summary: Dict[str, Any],
    ) -> None:
        comp_rows = db.execute(
            "SELECT * FROM candidates WHERE verdict IN ('comparing','admitted') AND qb_hash IS NOT NULL"
        ).fetchall()
        by_group: Dict[str, List[sqlite3.Row]] = {}
        for r in comp_rows:
            by_group.setdefault(r["group_key"], []).append(r)

        cur_dt = now8()
        for gk, members in by_group.items():
            # 组起点取组内最早见时间或发布时间
            anchor_times: List[datetime] = []
            for m in members:
                ts_str = m["first_seen_at"] or m["pub_time"]
                try:
                    dt = datetime.fromisoformat(ts_str)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=TZ8)
                    anchor_times.append(dt)
                except Exception:
                    pass
            if not anchor_times:
                continue
            group_start = min(anchor_times)
            age_hours = (cur_dt - group_start).total_seconds() / 3600.0
            if age_hours < self.compare_window_hours:
                continue

            # 评分排序：优先已下完，其次 quality_score
            scored: List[Tuple[Tuple[int, int, int], sqlite3.Row, Optional[Dict[str, Any]]]] = []
            for m in members:
                h = str(m["qb_hash"] or "").lower()
                qt = qb_by_hash.get(h)
                prog = float(qt.get("progress", 0) or 0) if qt else 0.0
                done_flag = 1 if prog >= 1.0 else 0
                sc = int(m["quality_score"] or score_candidate(m["title"], m["size_bytes"], m["media_class"], self.domestic_prefer))
                scored.append(((sc, done_flag, int(m["size_bytes"] or 0)), m, qt))

            scored.sort(key=lambda x: x[0], reverse=True)
            winner_tuple = scored[0]
            winner = winner_tuple[1]
            winner_qt = winner_tuple[2]
            winner_prog = float(winner_qt.get("progress", 0) or 0) if winner_qt else 0.0

            # 必须等冠军真正下载完成 (progress == 100%) 才淘汰备选并开始计时延迟上传
            if not winner_qt or winner_prog < 1.0:
                continue

            self._finalize_group_winner(qb, db, gk, winner, [x[1] for x in scored[1:]], winner_qt, qb_by_hash, summary)

    def _get_tmdb_client(self) -> Optional[Any]:
        vh = self.video_handler
        if vh is not None and getattr(vh, "renamer", None) is not None:
            tc = getattr(vh.renamer, "tmdb_client", None)
            if tc is not None:
                return tc
        tcfg = dict(self.full_config.get("tmdb") or {})
        api_key = str(tcfg.get("api_key", "") or "").strip()
        if not api_key:
            return None
        base_url = str(tcfg.get("base_url", "") or "").strip() or None
        fp = f"{api_key}|{base_url or ''}"
        if self._tmdb_fallback_client is None or self._tmdb_fallback_fp != fp:
            from ..tmdb_client import TMDBClient
            self._tmdb_fallback_client = TMDBClient(
                api_key=api_key,
                retry_count=int(tcfg.get("retry_count", 2) or 2),
                timeout=int(tcfg.get("timeout", 15) or 15),
                base_url=base_url,
                rate_limit_per_sec=tcfg.get("rate_limit_per_sec"),
            )
            self._tmdb_fallback_fp = fp
        return self._tmdb_fallback_client

    def _resolve_tmdb_cached(
        self,
        db: sqlite3.Connection,
        title: str,
        year: str,
        vtype: str,
        season_num: Optional[int] = None,
        extra_names: Optional[List[str]] = None,
    ) -> Tuple[Optional[str], int]:
        norm_q = _norm_title_cmp(title)
        if not norm_q:
            return None, 0
        s_tag = f"S{season_num}" if (vtype == "tv" and season_num is not None) else ""
        ckey = f"{vtype}|{norm_q}|{year}|{s_tag}"
        row = db.execute("SELECT tmdb_id, season_ep_count, updated_at FROM tmdb_cache WHERE cache_key=?", (ckey,)).fetchone()
        if row:
            tid = row["tmdb_id"] or None
            ep_cnt = int(row["season_ep_count"] or 0)
            try:
                age_h = (now8() - datetime.fromisoformat(row["updated_at"])).total_seconds() / 3600.0
            except Exception:
                age_h = 999.0
            if tid and (not s_tag or ep_cnt > 0 or age_h < 24.0):
                return tid, ep_cnt
            if not tid and age_h < 48.0:
                return None, 0

        tc = self._get_tmdb_client()
        if tc is None:
            return None, 0

        queries = [q.strip() for q in ([title] + (extra_names or [])) if q and q.strip()]
        seen_q: List[str] = []
        for q in queries:
            if q not in seen_q:
                seen_q.append(q)

        matched_id: Optional[str] = None
        matched_title = ""
        orig_title = ""
        ep_cnt = 0
        yr_int = int(year) if year and year.isdigit() else None

        for q in seen_q[:2]:
            try:
                res = tc.search_movie(q, year=yr_int) if vtype == "movie" else tc.search_tv(q, year=yr_int)
                results = (res or {}).get("results") or []
                if not results and yr_int:
                    res = tc.search_movie(q, year=None) if vtype == "movie" else tc.search_tv(q, year=None)
                    results = (res or {}).get("results") or []
                if not results:
                    continue
                def _tmdb_rank(item):
                    nt = _norm_title_cmp(item.get("title") or item.get("name") or "")
                    no = _norm_title_cmp(item.get("original_title") or item.get("original_name") or "")
                    exact_t = 1 if norm_q in (nt, no) else 0
                    dstr = str(item.get("release_date") or item.get("first_air_date") or "")
                    y_match = 0
                    if yr_int and dstr[:4].isdigit():
                        diff = abs(int(dstr[:4]) - yr_int)
                        y_match = 2 if diff == 0 else (1 if diff == 1 else -1)
                    pop = float(item.get("popularity") or 0) + float(item.get("vote_count") or 0) * 0.5
                    return (exact_t, y_match, pop)

                chosen = max(results[:5], key=_tmdb_rank)
                if chosen.get("id"):
                    matched_id = str(chosen["id"])
                    matched_title = str(chosen.get("title") or chosen.get("name") or "")
                    orig_title = str(chosen.get("original_title") or chosen.get("original_name") or "")
                    break
            except Exception as e:
                logger.debug(f"[rss_picker] TMDB 搜索异常 ({q}): {e}")

        if matched_id and vtype == "tv" and season_num is not None:
            try:
                sd = tc.get_season_details(int(matched_id), int(season_num))
                if sd and isinstance(sd.get("episodes"), list):
                    ep_cnt = len(sd["episodes"])
            except Exception:
                pass

        db.execute(
            """INSERT INTO tmdb_cache(cache_key, tmdb_id, matched_title, orig_title, season_ep_count, updated_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(cache_key) DO UPDATE SET
                 tmdb_id=excluded.tmdb_id,
                 matched_title=excluded.matched_title,
                 orig_title=excluded.orig_title,
                 season_ep_count=excluded.season_ep_count,
                 updated_at=excluded.updated_at""",
            (ckey, matched_id or "", matched_title, orig_title, ep_cnt, now8().isoformat()),
        )
        db.commit()
        return matched_id, ep_cnt

    def _query_emya_db_media(
        self,
        tmdb_id: Optional[str],
        names: List[str],
        year: str,
        vtype: str,
        season_num: Optional[int],
        ep_span: Optional[Tuple[int, int]],
    ) -> Optional[Dict[str, Any]]:
        edbc = dict(self.full_config.get("emya_db") or {})
        if str(edbc.get("enabled", False)).lower() != "true":
            return None
        fp = f"{edbc.get('host')}:{edbc.get('port')}:{edbc.get('user')}:{edbc.get('database')}"
        try:
            import pymysql
            if self._emya_db_conn is not None and self._emya_db_fp == fp:
                try:
                    self._emya_db_conn.ping(reconnect=True)
                    conn = self._emya_db_conn
                except Exception:
                    self._emya_db_conn = None
            if self._emya_db_conn is None or self._emya_db_fp != fp:
                conn = pymysql.connect(
                    host=str(edbc.get("host", "localhost") or "localhost"),
                    port=int(edbc.get("port", 3306) or 3306),
                    user=str(edbc.get("user", "root") or "root"),
                    password=str(edbc.get("password", "") or ""),
                    database=str(edbc.get("database", "emya") or "emya"),
                    charset=str(edbc.get("charset", "utf8mb4") or "utf8mb4"),
                    connect_timeout=4,
                    read_timeout=6,
                    autocommit=True,
                )
                self._emya_db_conn = conn
                self._emya_db_fp = fp
        except Exception as e:
            logger.debug(f"[rss_picker] 连接 emya_db 失败: {e}")
            return None

        try:
            with conn.cursor(pymysql.cursors.DictCursor) as cur:
                list_ids: List[int] = []
                if tmdb_id:
                    cur.execute(
                        "SELECT id FROM video_list WHERE deleted_at IS NULL AND video_type=%s AND tmdb_id=%s",
                        (vtype, str(tmdb_id)),
                    )
                    list_ids = [int(r["id"]) for r in cur.fetchall()]

                if not list_ids and names:
                    norm_targets = {_norm_title_cmp(n) for n in names if n and len(_norm_title_cmp(n)) >= 2}
                    for raw_n in names:
                        q = (raw_n or "").strip()
                        if len(q) < 2:
                            continue
                        cur.execute(
                            """SELECT id, title, origin_title, YEAR(date_air) AS y
                               FROM video_list
                               WHERE deleted_at IS NULL AND video_type=%s AND (title=%s OR origin_title=%s)
                               LIMIT 10""",
                            (vtype, q, q),
                        )
                        for r in cur.fetchall():
                            ry = r.get("y")
                            if year and year.isdigit() and ry and abs(int(ry) - int(year)) > 1:
                                continue
                            if _norm_title_cmp(r.get("title") or "") in norm_targets or _norm_title_cmp(r.get("origin_title") or "") in norm_targets:
                                list_ids.append(int(r["id"]))
                        if list_ids:
                            break

                if not list_ids:
                    return {"found": False, "items": [], "ep_map": {}}

                ph = ",".join(["%s"] * len(list_ids))
                if vtype == "movie":
                    cur.execute(
                        f"""SELECT name, file_size, file_resolution, file_matadata, path_url
                            FROM video_media
                            WHERE deleted_at IS NULL AND status='complete' AND video_list_id IN ({ph})""",
                        tuple(list_ids),
                    )
                    return {"found": True, "items": cur.fetchall(), "ep_map": {}}

                # TV / Anime
                snum = int(season_num) if season_num is not None else 1
                params: List[Any] = list(list_ids) + [snum]
                ep_filter = ""
                if ep_span is not None:
                    ep_filter = " AND ve.episode_number BETWEEN %s AND %s"
                    params.extend([ep_span[0], ep_span[1]])
                cur.execute(
                    f"""SELECT ve.episode_number, vm.name, vm.file_size, vm.file_resolution, vm.file_matadata, vm.path_url
                        FROM video_media vm
                        JOIN video_episode ve ON ve.id = vm.video_episode_id
                        JOIN video_season vs ON vs.id = ve.video_season_id
                        WHERE vm.deleted_at IS NULL AND ve.deleted_at IS NULL AND vs.deleted_at IS NULL
                          AND vm.status='complete' AND vm.video_list_id IN ({ph}) AND vs.season_number=%s{ep_filter}""",
                    tuple(params),
                )
                ep_map: Dict[int, List[Dict[str, Any]]] = {}
                for r in cur.fetchall():
                    ep_no = int(r["episode_number"])
                    ep_map.setdefault(ep_no, []).append(r)
                return {"found": True, "items": [], "ep_map": ep_map}
        except Exception as e:
            logger.debug(f"[rss_picker] 查询 emya_db 异常: {e}")
            return None
        finally:
            pass

    def _query_emya_http_media(
        self,
        tmdb_id: Optional[str],
        names: List[str],
        vtype: str,
        season_num: Optional[int],
        ep_span: Optional[Tuple[int, int]],
    ) -> Optional[Dict[str, Any]]:
        if not self.emya_api_url or not self.emya_api_key:
            return None
        hdrs = {"X-Emby-Token": self.emya_api_key, "User-Agent": "EmyaRssPicker/1.0"}

        def get_json(path: str) -> Optional[Any]:
            req = urllib.request.Request(self.emya_api_url + path, headers=hdrs)
            with urllib.request.urlopen(req, timeout=8) as resp:
                return json.loads(resp.read().decode("utf-8", "ignore"))

        try:
            now_ts = time.time()
            if self._emya_api_uid_cache and self._emya_api_uid_cache[1] > now_ts:
                uid = self._emya_api_uid_cache[0]
            else:
                users = get_json("/emby/Users") or []
                if not isinstance(users, list) or not users:
                    return None
                uid = str(users[0].get("Id") or "")
                if not uid:
                    return None
                self._emya_api_uid_cache = (uid, now_ts + 300)

            item_type = "Movie" if vtype == "movie" else "Series"
            matched: List[Dict[str, Any]] = []
            if tmdb_id:
                res = get_json(
                    f"/emby/Users/{urllib.parse.quote(uid)}/Items?AnyProviderIdEquals=tmdb.{urllib.parse.quote(str(tmdb_id))}&IncludeItemTypes={item_type}&Recursive=true&Fields=MediaSources,ProviderIds"
                ) or {}
                matched = res.get("Items") or []
            if not matched and names:
                norm_targets = {_norm_title_cmp(n) for n in names if n and len(_norm_title_cmp(n)) >= 2}
                for q in names[:2]:
                    res = get_json(
                        f"/emby/Users/{urllib.parse.quote(uid)}/Items?SearchTerm={urllib.parse.quote(q)}&IncludeItemTypes={item_type}&Recursive=true&Fields=MediaSources,ProviderIds"
                    ) or {}
                    for it in (res.get("Items") or []):
                        if _norm_title_cmp(it.get("Name") or "") in norm_targets or _norm_title_cmp(it.get("OriginalTitle") or "") in norm_targets:
                            matched.append(it)
                    if matched:
                        break

            if not matched:
                return {"found": False, "items": [], "ep_map": {}}

            def ms_to_rows(item_obj: Dict[str, Any]) -> List[Dict[str, Any]]:
                out_rows: List[Dict[str, Any]] = []
                for ms in (item_obj.get("MediaSources") or []):
                    out_rows.append({
                        "name": ms.get("Name") or item_obj.get("Name") or "",
                        "file_size": int(ms.get("Size") or 0),
                        "file_resolution": "",
                        "file_matadata": {"MediaStreams": ms.get("MediaStreams") or []},
                        "path_url": ms.get("Path") or "",
                    })
                return out_rows

            if vtype == "movie":
                items: List[Dict[str, Any]] = []
                for it in matched:
                    items.extend(ms_to_rows(it))
                return {"found": True, "items": items, "ep_map": {}}

            snum = int(season_num) if season_num is not None else 1
            ep_map: Dict[int, List[Dict[str, Any]]] = {}
            for it in matched[:2]:
                sid = it.get("Id")
                if not sid:
                    continue
                ep_res = get_json(
                    f"/emby/Shows/{urllib.parse.quote(str(sid))}/Episodes?Season={snum}&UserId={urllib.parse.quote(uid)}&Fields=MediaSources"
                ) or {}
                for ep in (ep_res.get("Items") or []):
                    ep_no = int(ep.get("IndexNumber") or 0)
                    if ep_no <= 0:
                        continue
                    if ep_span and not (ep_span[0] <= ep_no <= ep_span[1]):
                        continue
                    ep_map.setdefault(ep_no, []).extend(ms_to_rows(ep))
            return {"found": True, "items": [], "ep_map": ep_map}
        except Exception as e:
            logger.debug(f"[rss_picker] 查询 Emby API 异常: {e}")
            return None

    def _row_to_quality_profile(
        self,
        row: Dict[str, Any],
        media_class: str,
    ) -> Tuple[Tuple[int, int, int, int], int, str]:
        meta_obj = row.get("file_matadata")
        if isinstance(meta_obj, str):
            try:
                meta_obj = json.loads(meta_obj)
            except Exception:
                meta_obj = None
        url_tail = ""
        purl = str(row.get("path_url") or "")
        if purl:
            try:
                url_tail = urllib.parse.unquote(purl.split("?", 1)[0].rsplit("/", 1)[-1])
            except Exception:
                pass
        label = " ".join(str(x) for x in (row.get("name") or "", row.get("file_resolution") or "", url_tail) if x)
        return extract_quality_profile(
            label=label,
            size_bytes=int(row.get("file_size") or 0),
            media_class=media_class,
            domestic_prefer=self.domestic_prefer,
            meta=meta_obj if isinstance(meta_obj, dict) else None,
        )

    def _emya_beats_or_equals(
        self,
        emya_prof: Tuple[Tuple[int, int, int, int], int, str],
        cand_prof: Tuple[Tuple[int, int, int, int], int, str],
        is_pack: bool = False,
        pack_ep_count: int = 1,
    ) -> bool:
        return emya_beats_or_equals(emya_prof, cand_prof, is_pack=is_pack, pack_ep_count=pack_ep_count)

    def _check_emya_library(
        self,
        db: sqlite3.Connection,
        title: str,
        desc: str,
        category: str,
        media_class: str,
        size_bytes: int,
        qb_name: str = "",
    ) -> Dict[str, Any]:
        if not self.emya_dedup_enabled:
            return {"skip": False, "detail": "", "in_emya": False}

        name, year, sxx, ekey = parse_episode_group(title, desc, category)
        primary_season_num = int(sxx[1:]) if (sxx.startswith("S") and sxx[1:].isdigit()) else None
        primary_ep_span = _parse_episode_span(ekey)

        extra_names: List[str] = []
        if qb_name:
            bm = re.match(r"^\[([^\]]+)\]", qb_name.strip())
            if bm and not re.match(r"^(?:1080|2160|720|4k|web|hdr)", bm.group(1), re.I):
                extra_names.append(bm.group(1).strip())
        search_names = [x for x in (extra_names + [name]) if x]

        cand_prof = extract_quality_profile(
            label=f"{qb_name} {title}",
            size_bytes=size_bytes,
            media_class=media_class,
            domestic_prefer=self.domestic_prefer,
        )

        any_in_emya = False
        for vtype in _infer_emya_lookup_vtypes(category, sxx, ekey, title, desc):
            season_num = primary_season_num if vtype == "tv" else None
            ep_span = primary_ep_span if vtype == "tv" else None

            tmdb_id, tmdb_season_eps = self._resolve_tmdb_cached(
                db, title=name, year=year, vtype=vtype, season_num=season_num, extra_names=extra_names
            )

            # 优先直连 emya_db，若未启用则回退原生 Emby API
            emya_data = self._query_emya_db_media(tmdb_id, search_names, year, vtype, season_num, ep_span)
            if emya_data is None:
                emya_data = self._query_emya_http_media(tmdb_id, search_names, vtype, season_num, ep_span)
            if not emya_data or not emya_data.get("found"):
                continue

            if vtype == "movie":
                items = emya_data.get("items") or []
                if not items:
                    continue
                any_in_emya = True
                profs = [self._row_to_quality_profile(r, media_class) for r in items]
                profs.sort(key=lambda p: (p[0], p[1]), reverse=True)
                best_prof = profs[0]
                if self._emya_beats_or_equals(best_prof, cand_prof, is_pack=False):
                    return {"skip": True, "detail": best_prof[2], "in_emya": True}
                continue

            ep_map: Dict[int, List[Dict[str, Any]]] = emya_data.get("ep_map") or {}
            if not ep_map:
                continue

            if ep_span is not None:
                # 单集或连集：目标范围内每一集在 Emya 都必须已有同级或更高画质
                ep_bests = []
                all_covered = True
                for ep_no in range(ep_span[0], ep_span[1] + 1):
                    rows = ep_map.get(ep_no) or []
                    if not rows:
                        all_covered = False
                        break
                    any_in_emya = True
                    profs = [self._row_to_quality_profile(r, media_class) for r in rows]
                    profs.sort(key=lambda p: (p[0], p[1]), reverse=True)
                    best_ep = profs[0]
                    if not self._emya_beats_or_equals(best_ep, cand_prof, is_pack=(ep_span[1] > ep_span[0]), pack_ep_count=(ep_span[1] - ep_span[0] + 1)):
                        all_covered = False
                        break
                    ep_bests.append(best_ep)
                if all_covered and ep_bests:
                    ep_bests.sort(key=lambda p: (p[0], p[1]))
                    return {"skip": True, "detail": ep_bests[0][2], "in_emya": True}
                continue

            # 整季包：需确认 Emya 该季集数已完整，且最弱一集画质 >= 整季包画质
            any_in_emya = True
            if tmdb_season_eps > 0 and len(ep_map) < tmdb_season_eps:
                continue
            if tmdb_season_eps <= 0 and len(ep_map) < 2:
                continue
            weakest = None
            all_ep_ok = True
            for rows in ep_map.values():
                profs = [self._row_to_quality_profile(r, media_class) for r in rows]
                profs.sort(key=lambda p: (p[0], p[1]), reverse=True)
                best_ep = profs[0]
                if not self._emya_beats_or_equals(best_ep, cand_prof, is_pack=True, pack_ep_count=len(ep_map)):
                    all_ep_ok = False
                    break
                if weakest is None or (best_ep[0], best_ep[1]) < (weakest[0], weakest[1]):
                    weakest = best_ep
            if all_ep_ok:
                return {"skip": True, "detail": weakest[2] if weakest else "matched", "in_emya": True}

        return {"skip": False, "detail": "", "in_emya": any_in_emya}

    def _finalize_group_winner(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        group_key: str,
        winner: sqlite3.Row,
        losers: List[sqlite3.Row],
        winner_qt: Optional[Dict[str, Any]],
        qb_by_hash: Dict[str, Dict[str, Any]],
        summary: Dict[str, Any],
    ) -> None:
        cur_iso = now8().isoformat()
        # 1. 锁定 group_key
        db.execute(
            "INSERT OR REPLACE INTO locked_groups(group_key, winner_id, winner_title, media_class, locked_at) VALUES (?,?,?,?,?)",
            (group_key, winner["torrent_id"], winner["title"], winner["media_class"], cur_iso),
        )
        # 把同一 group_key 仍在 pending 的也直接标记 skipped
        db.execute(
            "UPDATE candidates SET verdict='skip', reason='group_locked', decided_at=? WHERE group_key=? AND verdict='pending'",
            (cur_iso, group_key),
        )

        # 2. 删除所有落选版本（0 上传流量损耗）
        lose_hashes: List[str] = []
        for l in losers:
            lh = str(l["qb_hash"] or "").lower()
            if lh and lh in qb_by_hash:
                lose_hashes.append(qb_by_hash[lh]["hash"])
                qb_by_hash.pop(lh, None)
            db.execute(
                "UPDATE candidates SET verdict='eliminated', reason='lost_comparison', decided_at=? WHERE torrent_id=?",
                (cur_iso, l["torrent_id"]),
            )
            summary["eliminated"] += 1
        if lose_hashes:
            qb.delete_torrents(lose_hashes, delete_files=True)
            logger.info(f"[rss_picker] 组 {group_key} 选定冠军 {winner['torrent_id']}，已淘汰删除 {len(lose_hashes)} 个版本")

        # 3. 上传前再次比对 Emya 库：若已有更优或同级版本，直接放弃上传并删种
        wh = winner_qt["hash"] if winner_qt else winner["qb_hash"]
        mclass = winner["media_class"] or ("domestic_tv" if winner["domestic"] else "foreign")
        delay_h = self.domestic_delay_hours if mclass == "domestic_tv" else self.foreign_delay_hours
        if mclass != "domestic_tv" and delay_h > 0 and self.foreign_hot_delay_hours > 0 and int(winner["snatched"] or 0) >= self.foreign_hot_min_snatched:
            delay_h = min(delay_h, self.foreign_hot_delay_hours)

        emya_chk = self._check_emya_library(
            db,
            title=winner["title"],
            desc=winner["desc_text"] or "",
            category=winner["category"] or "tv",
            media_class=mclass,
            size_bytes=int(winner["size_bytes"] or 0),
            qb_name=(winner_qt.get("name") or "") if winner_qt else "",
        )
        if emya_chk.get("skip"):
            if wh:
                qb.delete_torrents([wh], delete_files=True)
                qb_by_hash.pop(str(wh).lower(), None)
            reason_str = f"emya_better:{emya_chk.get('detail') or ''}"
            db.execute(
                "UPDATE candidates SET verdict='eliminated', reason=?, decided_at=? WHERE torrent_id=?",
                (reason_str, cur_iso, winner["torrent_id"]),
            )
            summary["eliminated"] += 1
            summary["emya_skipped"] += 1
            logger.info(f"[rss_picker] Emya 库已有更优或同级版本 ({emya_chk.get('detail')})，放弃上传并删种: {winner['title'][:50]}")
            db.commit()
            return

        # 4. 路由冠军：国产剧洗码直传 / 外剧和动漫留池等待秒传
        if wh:
            qb.remove_tags(wh, ["picker-hold"])
            if delay_h <= 0:
                qb.add_tags(wh, ["picker-ready"])
                db.execute(
                    "UPDATE candidates SET verdict='ready', reason='winner_immediate_upload', decided_at=? WHERE torrent_id=?",
                    (cur_iso, winner["torrent_id"]),
                )
                logger.info(f"[rss_picker] 冠军立即释放上传 ({mclass}): {winner['title'][:50]}")
            else:
                comp_on = float(winner_qt.get("completion_on", 0) or 0) if winner_qt else 0
                base_ts = comp_on if comp_on > 0 else time.time()
                wake_ts = int(base_ts + delay_h * 3600)
                qb.add_tags(wh, [f"picker-wait-{wake_ts}"])
                db.execute(
                    "UPDATE candidates SET verdict='rapid_wait', reason='waiting_rapid_upload', decided_at=? WHERE torrent_id=?",
                    (cur_iso, winner["torrent_id"]),
                )
                logger.info(f"[rss_picker] 冠军留池等秒传 {delay_h:.0f}h ({mclass}): {winner['title'][:50]}")
        summary["winners"] += 1
        db.commit()

    def _reconcile_orphan_hold_torrents(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        qb_by_hash: Dict[str, Dict[str, Any]],
        summary: Dict[str, Any],
    ) -> None:
        """自动接管 qB 中已下完且超过对比窗、但 DB 无 comparing/admitted 记录的孤儿 picker-hold 种子，防止死锁缓冲池。"""
        active_hashes = {
            str(r[0]).lower()
            for r in db.execute(
                "SELECT qb_hash FROM candidates WHERE qb_hash IS NOT NULL AND verdict IN ('comparing','admitted','rapid_wait','ready')"
            ).fetchall()
        }
        now_ts = time.time()
        cur_iso = now8().isoformat()
        min_age_sec = max(60.0, float(self.compare_window_hours) * 3600.0)
        changed = False

        for h_low, qt in list(qb_by_hash.items()):
            if h_low in active_hashes:
                continue
            tags = _parse_qb_tags(qt)
            if "picker-hold" not in tags or "picker-ready" in tags or any(x.startswith("picker-wait-") for x in tags):
                continue
            if float(qt.get("progress", 0) or 0) < 1.0:
                continue
            added_on = float(qt.get("added_on") or 0)
            comp_on = float(qt.get("completion_on") or 0)
            base_age_ts = added_on if added_on > 0 else comp_on
            if base_age_ts <= 0 or (now_ts - base_age_ts) < min_age_sec:
                continue

            raw_name = str(qt.get("name") or "")
            clean_en = re.sub(r"^\[[^\]]+\]\.", "", raw_name).replace(".", " ").strip()
            matched_row = None
            if clean_en:
                prefix = clean_en[:40]
                matched_row = db.execute(
                    "SELECT * FROM candidates WHERE title LIKE ? AND (qb_hash IS NULL OR qb_hash='') ORDER BY pub_time DESC LIMIT 1",
                    (f"%{prefix}%",),
                ).fetchone()

            chk_title = (matched_row["title"] if matched_row else clean_en) or raw_name
            chk_desc = (matched_row["desc_text"] if matched_row else "") or ""
            chk_cat = (matched_row["category"] if matched_row else "tv") or "tv"
            chk_mclass = (matched_row["media_class"] if matched_row else None) or _classify_media(chk_cat, chk_title, chk_desc)
            chk_size = int((matched_row["size_bytes"] if matched_row else 0) or _torrent_actual_bytes(qt))

            inner_name = raw_name
            try:
                tfiles = qb.torrent_files(qt["hash"])
                if len(tfiles) == 1 and tfiles[0].get("name"):
                    inner_name = Path(str(tfiles[0]["name"])).name
            except Exception:
                pass

            emya_chk = self._check_emya_library(
                db,
                title=chk_title,
                desc=chk_desc,
                category=chk_cat,
                media_class=chk_mclass,
                size_bytes=chk_size,
                qb_name=inner_name or raw_name,
            )
            if emya_chk.get("skip"):
                qb.delete_torrents([qt["hash"]], delete_files=True)
                qb_by_hash.pop(h_low, None)
                if matched_row:
                    db.execute(
                        "UPDATE candidates SET verdict='eliminated', reason=?, decided_at=? WHERE torrent_id=?",
                        (f"orphan_emya_better:{emya_chk.get('detail') or ''}", cur_iso, matched_row["torrent_id"]),
                    )
                summary["eliminated"] += 1
                summary["emya_skipped"] += 1
                changed = True
                logger.info(f"[rss_picker] 孤儿种子已在 Emya 库中 ({emya_chk.get('detail')})，清理删种: {raw_name[:50]}")
                continue

            delay_h = self.domestic_delay_hours if chk_mclass == "domestic_tv" else self.foreign_delay_hours
            _snatched = int(matched_row["snatched"] or 0) if matched_row else 0
            if chk_mclass != "domestic_tv" and delay_h > 0 and self.foreign_hot_delay_hours > 0 and _snatched >= self.foreign_hot_min_snatched:
                delay_h = min(delay_h, self.foreign_hot_delay_hours)
            qb.remove_tags(qt["hash"], ["picker-hold"])
            new_tags = [x for x in tags if x != "picker-hold"]
            if delay_h <= 0:
                qb.add_tags(qt["hash"], ["picker-ready"])
                new_tags.append("picker-ready")
                if matched_row:
                    db.execute(
                        "UPDATE candidates SET verdict='ready', reason='orphan_immediate_upload', decided_at=?, qb_hash=? WHERE torrent_id=?",
                        (cur_iso, h_low, matched_row["torrent_id"]),
                    )
                logger.info(f"[rss_picker] 接管孤儿种子立即释放上传 ({chk_mclass}): {raw_name[:50]}")
            else:
                base_wait = comp_on if comp_on > 0 else base_age_ts
                wake_ts = int(base_wait + delay_h * 3600)
                wtag = f"picker-wait-{wake_ts}"
                qb.add_tags(qt["hash"], [wtag])
                new_tags.append(wtag)
                if matched_row:
                    db.execute(
                        "UPDATE candidates SET verdict='rapid_wait', reason='orphan_recovered', decided_at=?, qb_hash=? WHERE torrent_id=?",
                        (cur_iso, h_low, matched_row["torrent_id"]),
                    )
                logger.info(f"[rss_picker] 接管孤儿种子转入等秒传 ({chk_mclass}): {raw_name[:50]}")
            qt["tags"] = ", ".join(new_tags)
            summary["winners"] += 1
            changed = True

        if changed:
            db.commit()

    def _map_qb_path(self, remote_path: str) -> str:
        norm = remote_path.replace("\\", "/")
        for src_prefix, dst_prefix in sorted(self.path_mappings.items(), key=lambda x: len(x[0]), reverse=True):
            sp = src_prefix.replace("\\", "/").rstrip("/")
            dp = dst_prefix.replace("\\", "/").rstrip("/")
            if norm == sp or norm.startswith(sp + "/"):
                return dp + norm[len(sp):]
        if norm.startswith("/downloads/") and not os.path.exists(norm) and os.path.exists("/qb-downloads"):
            return "/qb-downloads" + norm[len("/downloads"):]
        return norm

    def _get_yun139_probe_ctx(self) -> Optional[Tuple[Any, str, bool]]:
        proc = dict(self.full_config.get("processing") or {})
        raw_targets = str(proc.get("upload_targets", "emos") or "emos").lower()
        if "yun139" not in raw_targets and raw_targets != "all":
            return None
        vh = self.video_handler
        if vh is not None and getattr(vh, "yun139_uploader", None) is not None:
            up = vh.yun139_uploader
            if getattr(up, "client", None) is not None:
                return up.client, getattr(up, "parent_id", "/") or "/", bool(getattr(up.client, "app_mode", False))

        ycfg = dict(self.full_config.get("yun139") or {})
        auth = str(ycfg.get("authorization", "") or "").split("#")[0].split(";")[0].strip()
        if not auth:
            return None
        cloud_type_str = str(ycfg.get("cloud_type", "personal_new") or "personal_new").strip()
        cloud_id = str(ycfg.get("cloud_id", "") or "").strip()
        parent_id = str(ycfg.get("parent_id", "/") or "/").split("#")[0].split(";")[0].strip() or "/"
        custom_part_size = int(ycfg.get("custom_part_size", 0) or 0)
        app_mode = str(ycfg.get("app_mode", False)).lower() == "true"
        fp = f"{auth}|{cloud_type_str}|{cloud_id}|{app_mode}|{custom_part_size}"
        if self._yun139_fallback_client is None or self._yun139_fallback_fp != fp:
            from ...upload.yun139_client import Yun139, CloudType
            try:
                ct = CloudType(cloud_type_str)
            except Exception:
                ct = CloudType.PERSONAL_NEW
            self._yun139_fallback_client = Yun139(
                authorization=auth,
                cloud_type=ct,
                cloud_id=cloud_id,
                custom_part_size=custom_part_size,
                app_mode=app_mode,
            )
            self._yun139_fallback_fp = fp
        return self._yun139_fallback_client, parent_id, app_mode

    def _get_torrent_video_paths(self, qb: QbClient, t: Dict[str, Any]) -> List[Path]:
        video_exts = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".ts", ".m2ts")
        save_path = str(t.get("save_path") or "").rstrip("/")
        files = qb.torrent_files(t["hash"])
        found: List[Tuple[int, Path]] = []
        for f in files:
            rel = str(f.get("name") or "").lstrip("/")
            if not rel.lower().endswith(video_exts):
                continue
            local_str = self._map_qb_path(f"{save_path}/{rel}" if save_path else rel)
            p = Path(local_str)
            if p.is_file():
                found.append((int(f.get("size") or p.stat().st_size), p))
        if not found:
            content_path = str(t.get("content_path") or "")
            if content_path:
                cp = Path(self._map_qb_path(content_path))
                if cp.is_file() and cp.suffix.lower() in video_exts:
                    found.append((cp.stat().st_size, cp))
                elif cp.is_dir():
                    for p in cp.rglob("*"):
                        if p.is_file() and p.suffix.lower() in video_exts:
                            found.append((p.stat().st_size, p))
        big = [p for sz, p in found if sz >= 50 * 1024 * 1024]
        return big if big else [p for _, p in found]

    def _get_or_compute_sha256(self, db: sqlite3.Connection, fpath: Path) -> Tuple[str, int, bool]:
        st = fpath.stat()
        key = str(fpath)
        row = db.execute(
            "SELECT file_size, mtime_ns, sha256, rapid_hit FROM file_hashes WHERE file_path=?",
            (key,),
        ).fetchone()
        if row and int(row["file_size"]) == st.st_size and int(row["mtime_ns"]) == st.st_mtime_ns and row["sha256"]:
            return str(row["sha256"]), st.st_size, bool(row["rapid_hit"])

        h = hashlib.sha256()
        with open(fpath, "rb") as fp:
            for chunk in iter(lambda: fp.read(4 * 1024 * 1024), b""):
                h.update(chunk)
        digest = h.hexdigest()
        db.execute(
            """INSERT INTO file_hashes(file_path, file_size, mtime_ns, sha256, rapid_hit, updated_at)
               VALUES (?,?,?,?,0,?)
               ON CONFLICT(file_path) DO UPDATE SET
                 file_size=excluded.file_size,
                 mtime_ns=excluded.mtime_ns,
                 sha256=excluded.sha256,
                 rapid_hit=0,
                 updated_at=excluded.updated_at""",
            (key, st.st_size, st.st_mtime_ns, digest, now8().isoformat()),
        )
        db.commit()
        return digest, st.st_size, False

    def _probe_torrent_rapid(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        t: Dict[str, Any],
        ctx: Tuple[Any, str, bool],
    ) -> str:
        from ...upload.yun139_client import FileInfo

        client, parent_id, app_mode = ctx
        video_paths = self._get_torrent_video_paths(qb, t)
        if not video_paths:
            return "error"

        for fpath in video_paths:
            try:
                sha, fsize, already_hit = self._get_or_compute_sha256(db, fpath)
                if already_hit:
                    continue
                part_size = client._get_part_size(fsize)
                part_infos = [{
                    "partNumber": 1,
                    "partSize": min(part_size, fsize),
                    "parallelHashCtx": {"partOffset": 0},
                }]
                probe_name = f"__rss_probe_{sha[:8]}_{fpath.name}"
                resp = client.rapid_upload(
                    sha256=sha,
                    size=fsize,
                    filename=probe_name,
                    parent_id=parent_id,
                    part_infos=part_infos,
                    app_mode=app_mode,
                    is_pc_client=False,
                )
                if not resp.get("success"):
                    return "miss"

                # 秒传命中：清理探测产生的临时云端文件（随后交由 VideoHandler 正常重命名+入库+删本地文件）
                if resp.get("rapidUpload") and resp.get("fileId"):
                    try:
                        client.delete(
                            FileInfo(
                                id=resp["fileId"],
                                name=resp.get("fileName") or probe_name,
                                size=fsize,
                                is_folder=False,
                                created_time=datetime.now(),
                                modified_time=datetime.now(),
                            )
                        )
                    except Exception as de:
                        logger.warning(f"[rss_picker] 清理秒传探测临时文件失败 (fileId={resp.get('fileId')}): {de}")
                db.execute("UPDATE file_hashes SET rapid_hit=1 WHERE file_path=?", (str(fpath),))
                db.commit()
            except Exception as e:
                logger.warning(f"[rss_picker] 秒传探测异常 ({fpath.name}): {e}")
                return "error"
        return "hit"

    def _wake_expired(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        pool_torrents: List[Dict[str, Any]],
        summary: Dict[str, Any],
    ) -> None:
        now_ts = time.time()
        probe_due: List[Tuple[float, int, Dict[str, Any], List[str]]] = []

        cap_bytes = max(1.0, self.pool_cap_gb) * (1024 ** 3)
        pool_bytes = sum(_torrent_actual_bytes(x) for x in pool_torrents)
        ready_count = sum(1 for x in pool_torrents if "picker-ready" in _parse_qb_tags(x))
        high_pressure = pool_bytes >= cap_bytes * (self.pool_high_watermark_pct / 100.0)

        meta_rows = db.execute(
            "SELECT LOWER(qb_hash) AS h, COALESCE(next_probe_ts, 0) AS next_probe_ts, COALESCE(probe_count, 0) AS probe_count, decided_at FROM candidates WHERE qb_hash IS NOT NULL"
        ).fetchall()
        probe_meta = {
            str(r["h"]): (float(r["next_probe_ts"] or 0), int(r["probe_count"] or 0), r["decided_at"])
            for r in meta_rows
        }

        for t in pool_torrents:
            if float(t.get("progress", 0) or 0) < 1.0:
                continue
            tags = _parse_qb_tags(t)
            wait_tags = [x for x in tags if x.startswith("picker-wait-")]
            if not wait_tags:
                continue
            try:
                gate_ts = min(int(x.split("-")[-1]) for x in wait_tags)
            except ValueError:
                continue

            # 1. 保底时间到或已关闭等秒传延迟：直接唤醒进入洗码上传流程（上传后自动删种删文件）
            delay_disabled = (self.foreign_delay_hours <= 0 and self.foreign_hot_delay_hours <= 0)
            if now_ts >= gate_ts or delay_disabled:
                rsn_w = "delay_disabled_woken" if (delay_disabled and now_ts < gate_ts) else "delay_expired_woken"
                self._wake_single_torrent(qb, db, t, wait_tags, rsn_w, summary=summary)
                summary["woken"] += 1
                continue

            # 2. 未到保底时间：检查是否到达周期性试秒传时间
            if self.rapid_probe_interval_hours > 0 and not self.dry_run:
                h_low = t["hash"].lower()
                next_ts, pcnt, _ = probe_meta.get(h_low, (0.0, 0, None))
                if now_ts >= next_ts:
                    probe_due.append((next_ts, gate_ts, t, wait_tags))

        if not probe_due:
            return

        ctx = self._get_yun139_probe_ctx()
        if ctx is None:
            return

        probe_due.sort(key=lambda x: x[0])
        # 单轮最多探测 8 个已完下载任务，避免大量任务同时完成时长时间阻塞轮询
        for _, gate_ts, t, wait_tags in probe_due[:24]:
            h_low = t["hash"].lower()
            outcome = self._probe_torrent_rapid(qb, db, t, ctx)
            summary["probed"] += 1
            cur_iso = now8().isoformat()
            if outcome == "hit":
                db.execute(
                    "UPDATE candidates SET probe_count=COALESCE(probe_count,0)+1, last_probe_at=?, last_probe_result='hit' WHERE LOWER(qb_hash)=?",
                    (cur_iso, h_low),
                )
                db.commit()
                st_w = self._wake_single_torrent(qb, db, t, wait_tags, "rapid_probe_hit", summary=summary)
                summary["probe_hits"] += 1
                summary["woken"] += 1
                if st_w == "woken":
                    ready_count += 1
            elif outcome == "miss":
                next_ts = min(float(gate_ts), now_ts + self.rapid_probe_interval_hours * 3600.0)
                db.execute(
                    "UPDATE candidates SET probe_count=COALESCE(probe_count,0)+1, last_probe_at=?, last_probe_result='miss', next_probe_ts=? WHERE LOWER(qb_hash)=?",
                    (cur_iso, next_ts, h_low),
                )
                db.commit()
                left_h = max(0.0, (gate_ts - now_ts) / 3600.0)
                _pm = probe_meta.get(h_low, (0.0, 0, None))
                cnt_now = _pm[1] + 1
                wait_start = self._rapid_wait_start_ts(t, _pm[2])
                waited_h = max(0.0, (now_ts - wait_start) / 3600.0) if wait_start > 0 else 0.0
                if (
                    self.rapid_pressure_max_probes > 0
                    and cnt_now >= self.rapid_pressure_max_probes
                    and waited_h >= self.min_rapid_wait_hours
                    and high_pressure
                    and ready_count < 8
                ):
                    st_w = self._wake_single_torrent(
                        qb, db, t, wait_tags, f"rapid_miss_pressure_woken({cnt_now}x)", summary=summary
                    )
                    summary["woken"] += 1
                    summary["evicted"] += 1
                    if st_w == "woken":
                        ready_count += 1
                    logger.info(
                        f"[rss_picker] 高水位连续 {cnt_now} 次未秒传，提前出池上传腾空 (距保底 {left_h:.1f}h): {t.get('name', '')[:45]}"
                    )
                else:
                    logger.info(
                        f"[rss_picker] 秒传未命中，{self.rapid_probe_interval_hours:.1f}h 后重试 (第{cnt_now}次, 距保底 {left_h:.1f}h): {t.get('name', '')[:45]}"
                    )
            else:
                next_ts = min(float(gate_ts), now_ts + 3600.0)
                db.execute(
                    "UPDATE candidates SET probe_count=COALESCE(probe_count,0)+1, last_probe_at=?, last_probe_result='error', next_probe_ts=? WHERE LOWER(qb_hash)=?",
                    (cur_iso, next_ts, h_low),
                )
                db.commit()

    def _wake_single_torrent(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        t: Dict[str, Any],
        wait_tags: Optional[List[str]],
        reason: str,
        summary: Optional[Dict[str, Any]] = None,
    ) -> str:
        row = db.execute(
            "SELECT torrent_id, title, desc_text, category, media_class, size_bytes FROM candidates WHERE LOWER(qb_hash)=?",
            (t["hash"].lower(),),
        ).fetchone()
        if row is not None:
            emya_chk = self._check_emya_library(
                db,
                title=row["title"] or t.get("name", ""),
                desc=row["desc_text"] or "",
                category=row["category"] or "tv",
                media_class=row["media_class"] or "foreign",
                size_bytes=int(row["size_bytes"] or t.get("size") or 0),
                qb_name=t.get("name", ""),
            )
            if emya_chk.get("skip"):
                qb.delete_torrents([t["hash"]], delete_files=True)
                reason_str = f"emya_better:{emya_chk.get('detail') or ''}"
                db.execute(
                    "UPDATE candidates SET verdict='eliminated', reason=?, decided_at=? WHERE LOWER(qb_hash)=?",
                    (reason_str, now8().isoformat(), t["hash"].lower()),
                )
                db.commit()
                if summary is not None:
                    summary["eliminated"] = summary.get("eliminated", 0) + 1
                    summary["emya_skipped"] = summary.get("emya_skipped", 0) + 1
                logger.info(f"[rss_picker] Emya 库已有更优或同级版本 ({emya_chk.get('detail')})，取消唤醒上传并删种: {t.get('name', '')[:50]}")
                return "deleted"

        cur_tags = _parse_qb_tags(t)
        to_remove = ["picker-hold"] + (wait_tags or [x for x in cur_tags if x.startswith("picker-wait-")])
        qb.remove_tags(t["hash"], to_remove)
        qb.add_tags(t["hash"], ["picker-ready"])
        rm_set = set(to_remove)
        new_tags = [x for x in cur_tags if x not in rm_set]
        if "picker-ready" not in new_tags:
            new_tags.append("picker-ready")
        t["tags"] = ", ".join(new_tags)
        db.execute(
            "UPDATE candidates SET verdict='ready', reason=?, decided_at=? WHERE LOWER(qb_hash)=?",
            (reason, now8().isoformat(), t["hash"].lower()),
        )
        db.commit()
        logger.info(f"[rss_picker] 已唤醒出池上传 ({reason}): {t.get('name', '')[:50]}")
        return "woken" 

    def _reopen_siblings_for_aborted_hash(
        self,
        db: sqlite3.Connection,
        qb_by_hash: Dict[str, Dict[str, Any]],
        aborted_hash_low: str,
    ) -> None:
        """当某个 comparing 种子因死种/龟速/过期中止后，若同组无其他活跃任务，则自动放行同组其他免费候选重试"""
        row = db.execute(
            "SELECT torrent_id, group_key FROM candidates WHERE LOWER(qb_hash)=?",
            (aborted_hash_low,),
        ).fetchone()
        if not row or not row["group_key"]:
            return
        gk = row["group_key"]
        db.execute("DELETE FROM locked_groups WHERE winner_id=?", (row["torrent_id"],))
        still_active = db.execute(
            "SELECT 1 FROM candidates WHERE group_key=? AND verdict IN ('comparing','admitted','rapid_wait','ready','done') LIMIT 1",
            (gk,),
        ).fetchone()
        if still_active:
            return
        now_t = time.time()
        res = db.execute(
            "UPDATE candidates SET verdict='pending', reason='' "
            "WHERE group_key=? AND torrent_id!=? AND verdict='skip' "
            "AND reason IN ('inferior_in_pool','covered_in_pool','covered_by_pack','group_locked','group_covered') "
            "AND free=1 AND (COALESCE(free_until_ts,0)=0 OR free_until_ts>?)",
            (gk, row["torrent_id"], now_t + 1800),
        )
        if res.rowcount:
            logger.info(f"[rss_picker] 死种替补放行: 组 {gk} 已重开 {res.rowcount} 个免费替补候选")

    def _plan_partial_pack(
        self,
        db: sqlite3.Connection,
        title: str,
        desc: str,
        category: str,
        media_class: str,
        raw: bytes,
        upper_cap_bytes: int,
    ) -> Tuple[str, List[int], int, bool]:
        """针对超上限的剧集大包，按种子内文件比对 Emya 库，仅勾选缺失集数（<= upper_cap_bytes）"""
        t_root, t_files = _extract_torrent_files(raw)
        if len(t_files) < 2:
            return "oversize", [], 0, False
        video_files = []
        for idx, rel, fsz in t_files:
            ext = Path(rel).suffix.lower()
            if ext in _VIDEO_EXTS_SET and "sample" not in rel.lower():
                video_files.append((idx, rel, fsz))
        if len(video_files) < 2:
            return "oversize", [], 0, False

        name, year, sxx, _ = parse_episode_group(title, desc, category)
        season_num = int(sxx[1:]) if (sxx.startswith("S") and sxx[1:].isdigit()) else None
        extra_names: List[str] = []
        if t_root:
            bm = re.match(r"^\[([^\]]+)\]", t_root.strip())
            if bm and not re.match(r"^(?:1080|2160|720|4k|web|hdr)", bm.group(1), re.I):
                extra_names.append(bm.group(1).strip())
        search_names = [x for x in (extra_names + [name]) if x]
        tmdb_id, _ = self._resolve_tmdb_cached(
            db, title=name, year=year, vtype="tv", season_num=season_num, extra_names=extra_names
        )
        emya_data = self._query_emya_db_media(tmdb_id, search_names, year, "tv", season_num, None)
        if emya_data is None:
            emya_data = self._query_emya_http_media(tmdb_id, search_names, "tv", season_num, None)
        if not emya_data or not emya_data.get("found"):
            return "oversize_pack", [], sum(fsz for _, _, fsz in t_files), False

        ep_map: Dict[int, List[Dict[str, Any]]] = emya_data.get("ep_map") or {}
        if not ep_map:
            return "oversize_pack", [], sum(fsz for _, _, fsz in t_files), False

        cand_prof = extract_quality_profile(
            label=f"{t_root} {title}",
            size_bytes=sum(fsz for _, _, fsz in video_files) // max(1, len(video_files)),
            media_class=media_class,
            domestic_prefer=self.domestic_prefer,
        )

        skip_indices: List[int] = []
        keep_videos = 0
        wanted_bytes = 0
        for idx, rel, fsz in t_files:
            ext = Path(rel).suffix.lower()
            if ext not in _VIDEO_EXTS_SET:
                if fsz >= 30 * (1024 ** 2):
                    skip_indices.append(idx)
                else:
                    wanted_bytes += fsz
                continue
            if "sample" in rel.lower():
                skip_indices.append(idx)
                continue
            ep_no = _extract_ep_from_filename(rel)
            if ep_no is not None and ep_map.get(ep_no):
                profs = [self._row_to_quality_profile(er, media_class) for er in ep_map[ep_no]]
                profs.sort(key=lambda p: (p[0], p[1]), reverse=True)
                if self._emya_beats_or_equals(profs[0], cand_prof, is_pack=False):
                    skip_indices.append(idx)
                    continue
            keep_videos += 1
            wanted_bytes += fsz

        if keep_videos == 0:
            return "emya_all", skip_indices, 0, True
        if not skip_indices:
            return "oversize_pack", [], wanted_bytes, True
        if upper_cap_bytes > 0 and wanted_bytes > upper_cap_bytes:
            return "oversize_pack", [], wanted_bytes, True
        return "partial_ok", skip_indices, wanted_bytes, True

    def _admit_candidates(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        qb_by_hash: Dict[str, Dict[str, Any]],
        summary: Dict[str, Any],
        polled_free_ids: Optional[set] = None,
    ) -> None:
        d_str = now8().strftime("%Y-%m-%d")
        db.execute("INSERT OR IGNORE INTO ledger(date) VALUES (?)", (d_str,))
        db.commit()
        cost_used, _ = db.execute("SELECT admit_cost, admitted FROM ledger WHERE date=?", (d_str,)).fetchone()

        locked_rows = db.execute(
            "SELECT lg.group_key, COALESCE(c.quality_score, 0) AS sc "
            "FROM locked_groups lg LEFT JOIN candidates c ON lg.winner_id = c.torrent_id"
        ).fetchall()
        locked_keys = {r["group_key"] for r in locked_rows}
        locked_season_holders: Dict[str, List[Tuple[bool, Optional[Tuple[int, int]], int]]] = {}
        for r in locked_rows:
            ss_key, is_w, sp = _split_group_key(r["group_key"])
            locked_season_holders.setdefault(ss_key, []).append((is_w, sp, int(r["sc"] or 0)))

        comparing_rows = db.execute(
            "SELECT group_key, quality_score FROM candidates WHERE verdict IN ('comparing','admitted')"
        ).fetchall()
        best_comparing_score: Dict[str, int] = {}
        pool_season_holders: Dict[str, List[Tuple[bool, Optional[Tuple[int, int]], int]]] = {}
        for r in comparing_rows:
            gk = r["group_key"]
            sc = int(r["quality_score"] or 0)
            if sc > best_comparing_score.get(gk, -1):
                best_comparing_score[gk] = sc
            ss_key, is_w, sp = _split_group_key(gk)
            pool_season_holders.setdefault(ss_key, []).append((is_w, sp, sc))

        pool_bytes = sum(_torrent_actual_bytes(t) for t in qb_by_hash.values())
        dfree_gb = self._disk_free_gb()
        try:
            all_qb_list = qb.all_torrents()
            pending_bytes = sum(
                max(0, int(t.get("total_size") or t.get("size") or 0) - int(t.get("completed") or 0))
                for t in all_qb_list
                if t.get("state") in ("downloading", "stalledDL", "queuedDL", "metaDL", "forcedDL", "checkingDL", "allocating")
            )
        except Exception:
            pending_bytes = 0
        effective_free_gb = dfree_gb - (pending_bytes / (1024 ** 3))

        pendings = db.execute(
            "SELECT * FROM candidates WHERE verdict='pending' ORDER BY seeders DESC, quality_score DESC, pub_time DESC"
        ).fetchall()

        size_cap_bytes = int(self.max_torrent_size_gb * (1024 ** 3))
        max_admit_bytes = max(size_cap_bytes, self._size_cap_bytes_for_category("tv", missing_in_emya=True))
        cur_dt = now8()
        now_admit_ts = time.time()
        eligible_by_group: Dict[str, List[sqlite3.Row]] = {}
        missing_flag_by_tid: Dict[int, int] = {}
        partial_skip_map: Dict[int, List[int]] = {}
        effective_size_map: Dict[int, int] = {}
        solo_excluded_tids: set = set()
        torrent_prefetch_left = 12

        # 阶段 A：严格免费期校验、格式黑名单、区间覆盖、Emya 去重、尺寸裁决
        for r in pendings:
            tid = r["torrent_id"]
            gk = r["group_key"]
            title = r["title"]
            size_b = int(r["size_bytes"] or 0)
            size_gb_row = size_b / (1024 ** 3)

            if not r["free"]:
                db.execute("UPDATE candidates SET verdict='skip', reason='not_free', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                continue
            f_until = float(r["free_until_ts"] or 0)
            if f_until > 0:
                rem_free_h = (f_until - now_admit_ts) / 3600.0
                if rem_free_h <= 0:
                    db.execute("UPDATE candidates SET verdict='skip', reason='not_free', free=0, decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                    continue
                req_free_h = max(self.min_free_left_hours, size_gb_row / 25.0)
                if rem_free_h < req_free_h:
                    db.execute("UPDATE candidates SET verdict='skip', reason='free_expiring', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                    continue
            elif polled_free_ids is not None and tid not in polled_free_ids:
                try:
                    seen_dt = datetime.fromisoformat(r["first_seen_at"] or r["pub_time"])
                    if seen_dt.tzinfo is None:
                        seen_dt = seen_dt.replace(tzinfo=TZ8)
                    if (cur_dt - seen_dt).total_seconds() > 12 * 3600:
                        db.execute("UPDATE candidates SET verdict='skip', reason='not_free', free=0, decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                        continue
                except Exception:
                    pass
            if gk in locked_keys:
                db.execute("UPDATE candidates SET verdict='skip', reason='group_locked', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                continue
            grp = re.search(r"-([A-Za-z0-9@]+)\s*$", title or "")
            if grp and grp.group(1) in self.exclude_groups:
                allow_solo = False
                if self.solo_excluded_delay_hours >= 0:
                    try:
                        pdt = datetime.fromisoformat(r["pub_time"] or r["first_seen_at"])
                        if pdt.tzinfo is None:
                            pdt = pdt.replace(tzinfo=TZ8)
                        pub_age_h = (cur_dt - pdt).total_seconds() / 3600.0
                        if pub_age_h >= self.solo_excluded_delay_hours:
                            has_alt = db.execute(
                                "SELECT 1 FROM candidates WHERE group_key=? AND torrent_id!=? AND reason!='excluded_group' LIMIT 1",
                                (gk, tid),
                            ).fetchone()
                            if not has_alt:
                                allow_solo = True
                                solo_excluded_tids.add(tid)
                    except Exception:
                        pass
                if not allow_solo:
                    db.execute("UPDATE candidates SET verdict='skip', reason='excluded_group', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                    continue
            if self.exclude_bad_formats and _BAD_RELEASE_RE.search(title or ""):
                db.execute("UPDATE candidates SET verdict='skip', reason='bad_format', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                continue
            upper_cap_bytes = self._size_cap_bytes_for_category(r["category"], title, missing_in_emya=True)
            if upper_cap_bytes > 0 and size_b > upper_cap_bytes:
                partial_cap_bytes = int(self.max_partial_pack_gb * (1024 ** 3))
                if (
                    str(r["category"] or "tv").strip().lower() != "movie"
                    and self.max_partial_pack_gb > 0
                    and size_b <= partial_cap_bytes
                    and self.emya_dedup_enabled
                    and self.passkey
                ):
                    cache_f = qb.cache_dir / f"{tid}.torrent"
                    t_raw_p = None
                    if cache_f.exists() and cache_f.stat().st_size > 0:
                        try:
                            t_raw_p = cache_f.read_bytes()
                        except Exception:
                            t_raw_p = None
                    elif torrent_prefetch_left > 0:
                        try:
                            t_raw_p = qb.fetch_torrent(tid, self.passkey)
                            torrent_prefetch_left -= 1
                        except Exception:
                            t_raw_p = None
                    if t_raw_p:
                        p_status, p_skips, p_wanted, _ = self._plan_partial_pack(
                            db,
                            title=title,
                            desc=r["desc_text"] or "",
                            category=r["category"] or "tv",
                            media_class=r["media_class"] or ("domestic_tv" if r["domestic"] else "foreign"),
                            raw=t_raw_p,
                            upper_cap_bytes=upper_cap_bytes,
                        )
                        if p_status == "partial_ok":
                            partial_skip_map[tid] = p_skips
                            effective_size_map[tid] = p_wanted
                        elif p_status == "emya_all":
                            db.execute(
                                "UPDATE candidates SET verdict='skip', reason='emya_better:partial_all_exist', decided_at=? WHERE torrent_id=?",
                                (cur_dt.isoformat(), tid),
                            )
                            summary["emya_skipped"] += 1
                            continue
                        elif p_status == "oversize_pack":
                            db.execute(
                                "UPDATE candidates SET verdict='skip', reason='oversize_pack', decided_at=? WHERE torrent_id=?",
                                (cur_dt.isoformat(), tid),
                            )
                            continue
                        else:
                            db.execute("UPDATE candidates SET verdict='skip', reason='oversize', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                            continue
                    else:
                        continue
                else:
                    db.execute("UPDATE candidates SET verdict='skip', reason='oversize', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                    continue
            if int(r["seeders"] or 0) < self.min_seeders:
                try:
                    age_h = (cur_dt - datetime.fromisoformat(r["first_seen_at"] or r["pub_time"])).total_seconds() / 3600.0
                    if age_h > 6.0:
                        db.execute("UPDATE candidates SET verdict='skip', reason='no_seeders', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                except Exception:
                    pass
                continue

            sc = int(r["quality_score"] or 0)
            ss_key, cand_whole, cand_span = _split_group_key(gk)
            if any(
                _span_covers(hw, hsp, cand_whole, cand_span) and (hsc >= sc or hsc == 0)
                for hw, hsp, hsc in locked_season_holders.get(ss_key, ())
            ):
                db.execute("UPDATE candidates SET verdict='skip', reason='group_covered', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                continue

            if gk in best_comparing_score:
                if sc < best_comparing_score[gk]:
                    db.execute("UPDATE candidates SET verdict='skip', reason='inferior_in_pool', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                    continue
                if sc == best_comparing_score[gk]:
                    # 池内已在下载/对比同分版本，不重复下第二份
                    continue
            elif any(
                _span_covers(hw, hsp, cand_whole, cand_span) and hsc >= sc
                for hw, hsp, hsc in pool_season_holders.get(ss_key, ())
            ):
                db.execute("UPDATE candidates SET verdict='skip', reason='covered_in_pool', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                continue

            desc_txt = r["desc_text"] or ""
            mclass = r["media_class"] or ("domestic_tv" if r["domestic"] else "foreign")
            emya_chk = self._check_emya_library(
                db,
                title=title,
                desc=desc_txt,
                category=r["category"] or "tv",
                media_class=mclass,
                size_bytes=size_b,
            )
            # 若无中文名或体积较大且初筛未命中，预取 .torrent (仅几KB且命中缓存) 提取内部中文文件夹名二次查 Emya，防下完大包才删
            if (
                not emya_chk.get("skip")
                and self.emya_dedup_enabled
                and self.passkey
                and (size_b >= 6 * (1024 ** 3) or not re.search(r"[\u4e00-\u9fff]", f"{title} {desc_txt}"))
            ):
                cache_f = qb.cache_dir / f"{tid}.torrent"
                t_raw = None
                if cache_f.exists() and cache_f.stat().st_size > 0:
                    try:
                        t_raw = cache_f.read_bytes()
                    except Exception:
                        t_raw = None
                elif torrent_prefetch_left > 0:
                    try:
                        t_raw = qb.fetch_torrent(tid, self.passkey)
                        torrent_prefetch_left -= 1
                    except Exception:
                        t_raw = None
                t_root = _extract_torrent_root_name(t_raw) if t_raw else ""
                if t_root:
                    emya_chk = self._check_emya_library(
                        db,
                        title=title,
                        desc=desc_txt,
                        category=r["category"] or "tv",
                        media_class=mclass,
                        size_bytes=size_b,
                        qb_name=t_root,
                    )

            if emya_chk.get("skip"):
                reason_str = f"emya_better:{emya_chk.get('detail') or ''}"
                db.execute(
                    "UPDATE candidates SET verdict='skip', reason=?, decided_at=? WHERE torrent_id=?",
                    (reason_str, cur_dt.isoformat(), tid),
                )
                summary["emya_skipped"] += 1
                continue

            in_emya_flag = bool(emya_chk.get("in_emya", False))
            if tid in solo_excluded_tids and in_emya_flag:
                db.execute("UPDATE candidates SET verdict='skip', reason='excluded_group', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                continue
            eff_b = effective_size_map.get(tid, size_b)
            normal_cap_bytes = self._size_cap_bytes_for_category(r["category"], title, missing_in_emya=False)
            if tid not in partial_skip_map and normal_cap_bytes > 0 and eff_b > normal_cap_bytes and in_emya_flag:
                db.execute("UPDATE candidates SET verdict='skip', reason='oversize', decided_at=? WHERE torrent_id=?", (cur_dt.isoformat(), tid))
                continue
            missing_flag_by_tid[tid] = 0 if in_emya_flag else 1

            eligible_by_group.setdefault(gk, []).append(r)

        # 阶段 B：入池前元信息预对比——每组到达预对比窗后只挑最优 1 个入池下载，并剔除被同剧更大范围覆盖的小切片
        raw_winners: List[sqlite3.Row] = []
        for gk, grp_rows in eligible_by_group.items():
            if gk not in best_comparing_score and self.pre_compare_wait_hours > 0:
                anchors: List[datetime] = []
                for gr in grp_rows:
                    ts_s = gr["pub_time"] or gr["first_seen_at"]
                    if not ts_s:
                        continue
                    try:
                        dt = datetime.fromisoformat(ts_s)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=TZ8)
                        anchors.append(dt)
                    except Exception:
                        pass
                if anchors:
                    grp_age_h = (cur_dt - min(anchors)).total_seconds() / 3600.0
                    if grp_age_h < self.pre_compare_wait_hours:
                        summary["pre_compare_waiting"] += 1
                        continue

            grp_rows.sort(
                key=lambda x: (int(x["quality_score"] or 0), int(x["seeders"] or 0), int(x["size_bytes"] or 0)),
                reverse=True,
            )
            raw_winners.append(grp_rows[0])

        # 先按同剧区间覆盖宽度排序：全季 > 宽连集 > 单集，剔除同批里被完全包含的小切片
        def _cover_rank(row: sqlite3.Row) -> Tuple[int, int, int]:
            _, is_w, sp = _split_group_key(row["group_key"])
            width = 999999 if is_w else ((sp[1] - sp[0] + 1) if sp else 1)
            return (width, int(row["quality_score"] or 0), int(row["seeders"] or 0))

        raw_winners.sort(key=_cover_rank, reverse=True)
        chosen_season_spans: Dict[str, List[Tuple[bool, Optional[Tuple[int, int]], int]]] = {}
        winners_to_admit: List[sqlite3.Row] = []
        for w in raw_winners:
            ss_key, cw, csp = _split_group_key(w["group_key"])
            w_sc = int(w["quality_score"] or 0)
            if any(
                _span_covers(hw, hsp, cw, csp) and hsc >= w_sc
                for hw, hsp, hsc in chosen_season_spans.get(ss_key, ())
            ):
                db.execute(
                    "UPDATE candidates SET verdict='skip', reason='covered_by_pack', decided_at=? WHERE torrent_id=?",
                    (cur_dt.isoformat(), w["torrent_id"]),
                )
                continue
            chosen_season_spans.setdefault(ss_key, []).append((cw, csp, w_sc))
            winners_to_admit.append(w)

        def _admit_priority_key(x: sqlite3.Row) -> Tuple[int, int, int, int, str]:
            is_missing = missing_flag_by_tid.get(x["torrent_id"], 1)
            f_until_x = float(x["free_until_ts"] or 0)
            expiring_soon = 1 if (f_until_x > now_admit_ts and (f_until_x - now_admit_ts) <= 6 * 3600) else 0
            return (
                is_missing,
                expiring_soon,
                int(x["seeders"] or 0),
                int(x["quality_score"] or 0),
                str(x["pub_time"] or ""),
            )

        winners_to_admit.sort(key=_admit_priority_key, reverse=True)

        cap_bytes = max(1.0, self.pool_cap_gb) * (1024 ** 3)
        pool_reserved_bytes = sum(int(t.get("size") or 0) for t in qb_by_hash.values())
        reserved_cap_bytes = max(cap_bytes * 1.25, cap_bytes + min(max_admit_bytes, int(cap_bytes * 0.5)))
        comparing_cap_bytes = cap_bytes * (self.comparing_pool_max_pct / 100.0)
        comparing_reserved_bytes = sum(
            int(t.get("size") or 0) for t in qb_by_hash.values() if "picker-hold" in _parse_qb_tags(t)
        )
        max_queued_dl = 6

        # 高水位预排空：只预排空已满最低蹲守保护时长(min_rapid_wait_hours)的 rapid_wait，保护新入池外剧/动漫等秒传
        hwm_bytes = cap_bytes * (self.pool_high_watermark_pct / 100.0)
        if winners_to_admit and (pool_bytes >= hwm_bytes or effective_free_gb < self.disk_reserve_gb + 5.0):
            freed_pre = self._evict_seeding_for_space(qb, db, qb_by_hash, max(0, int(pool_bytes - hwm_bytes + 4 * (1024 ** 3))), summary)
            if freed_pre > 0:
                pool_bytes = max(0, pool_bytes - freed_pre)
                pool_reserved_bytes = max(0, pool_reserved_bytes - freed_pre)
                effective_free_gb += freed_pre / (1024 ** 3)
            excess_need = max(int(pool_bytes - hwm_bytes), 0) + 8 * (1024 ** 3)
            freed_sync_rw, _ = self._fifo_evict_rapid_wait(
                qb, db, qb_by_hash, excess_need, summary,
                reason="pool_hwm_predrain", min_wait_hours=self.min_rapid_wait_hours,
            )
            if freed_sync_rw > 0:
                pool_bytes = max(0, pool_bytes - freed_sync_rw)
                pool_reserved_bytes = max(0, pool_reserved_bytes - freed_sync_rw)
                effective_free_gb += freed_sync_rw / (1024 ** 3)

        rapid_drain_tried = False
        early_cmp_tried = False

        for r in winners_to_admit:
            tid = r["torrent_id"]
            gk = r["group_key"]
            title = r["title"]
            size_b = int(effective_size_map.get(tid, r["size_bytes"] or 0))
            size_gb = size_b / (1024 ** 3)
            sc = int(r["quality_score"] or 0)
            seeders_val = int(r["seeders"] or 0)

            if cost_used + size_gb > self.daily_download_budget_gb:
                continue

            # 同组已有更低分但尚未实质下载(<5%)的 comparing 版本，先清理让出槽位
            if gk in best_comparing_score and sc > best_comparing_score[gk]:
                freed_act, freed_res = self._abort_unstarted_inferior_in_group(qb, db, qb_by_hash, gk, sc, summary)
                if freed_act > 0 or freed_res > 0:
                    pool_bytes = max(0, pool_bytes - freed_act)
                    pool_reserved_bytes = max(0, pool_reserved_bytes - freed_res)
                    effective_free_gb += freed_act / (1024 ** 3)

            need_bytes = size_b
            # 保护期控制：限制对比/下载区占比不超过 comparing_pool_max_pct，先尝试提前裁决已下完的对比组
            if comparing_reserved_bytes > 0 and (comparing_reserved_bytes + need_bytes > comparing_cap_bytes) and not early_cmp_tried:
                freed_cmp_act, freed_cmp_res = self._evict_completed_comparing_for_space(qb, db, qb_by_hash, need_bytes, summary)
                early_cmp_tried = True
                if freed_cmp_act > 0 or freed_cmp_res > 0:
                    pool_bytes = max(0, pool_bytes - freed_cmp_act)
                    pool_reserved_bytes = max(0, pool_reserved_bytes - freed_cmp_res)
                    comparing_reserved_bytes = max(0, comparing_reserved_bytes - freed_cmp_res)
                    effective_free_gb += freed_cmp_act / (1024 ** 3)

            if comparing_reserved_bytes > 0 and (comparing_reserved_bytes + need_bytes > comparing_cap_bytes):
                # 下载对比区已达配额上限，留出剩余池空间给 rapid_wait 蹲守秒传
                continue

            # Tier 1: 物理空间或磁盘安全水位不足 → 先砍保种，再排空已满保护期的 rapid_wait，再裁决已完成对比组
            if (pool_bytes + need_bytes > cap_bytes) or (effective_free_gb - size_gb < self.disk_reserve_gb):
                freed_sync_bytes = self._evict_seeding_for_space(qb, db, qb_by_hash, need_bytes, summary)
                if freed_sync_bytes > 0:
                    pool_bytes = max(0, pool_bytes - freed_sync_bytes)
                    pool_reserved_bytes = max(0, pool_reserved_bytes - freed_sync_bytes)
                    effective_free_gb += freed_sync_bytes / (1024 ** 3)

            if ((pool_bytes + need_bytes > cap_bytes) or (effective_free_gb - size_gb < self.disk_reserve_gb)) and not rapid_drain_tried:
                freed_sync_rw, _ = self._fifo_evict_rapid_wait(
                    qb, db, qb_by_hash, max(need_bytes, 10 * (1024 ** 3)), summary,
                    reason="pool_fifo_evicted", min_wait_hours=self.min_rapid_wait_hours,
                )
                rapid_drain_tried = True
                if freed_sync_rw > 0:
                    pool_bytes = max(0, pool_bytes - freed_sync_rw)
                    pool_reserved_bytes = max(0, pool_reserved_bytes - freed_sync_rw)
                    effective_free_gb += freed_sync_rw / (1024 ** 3)

            if ((pool_bytes + need_bytes > cap_bytes) or (effective_free_gb - size_gb < self.disk_reserve_gb)) and not early_cmp_tried:
                freed_cmp_act, freed_cmp_res = self._evict_completed_comparing_for_space(qb, db, qb_by_hash, need_bytes, summary)
                early_cmp_tried = True
                if freed_cmp_act > 0 or freed_cmp_res > 0:
                    pool_bytes = max(0, pool_bytes - freed_cmp_act)
                    pool_reserved_bytes = max(0, pool_reserved_bytes - freed_cmp_res)
                    comparing_reserved_bytes = max(0, comparing_reserved_bytes - freed_cmp_res)
                    effective_free_gb += freed_cmp_act / (1024 ** 3)

            if (pool_bytes + need_bytes > cap_bytes) or (effective_free_gb - size_gb < self.disk_reserve_gb):
                # 若连老 rapid_wait 和已完成 comparing 都排空后仍放不下，则跳过等待下轮释放，不强踢未满保护期的新 rapid_wait
                continue

            # Tier 2: 队列总重或排队(queuedDL)过载 → 高优新种可抢占 0% 排队的低分旧种
            queued_cnt = sum(
                1 for t in qb_by_hash.values()
                if t.get("state") == "queuedDL" and float(t.get("progress", 0) or 0) < 0.02
            )
            while (pool_reserved_bytes + need_bytes > reserved_cap_bytes) or (queued_cnt >= max_queued_dl):
                preempted = self._preempt_lowest_queued_dl(qb, db, qb_by_hash, sc, seeders_val, best_comparing_score, summary)
                if not preempted:
                    break
                p_act, p_res = preempted
                pool_bytes = max(0, pool_bytes - p_act)
                pool_reserved_bytes = max(0, pool_reserved_bytes - p_res)
                comparing_reserved_bytes = max(0, comparing_reserved_bytes - p_res)
                effective_free_gb += p_act / (1024 ** 3)
                queued_cnt = sum(
                    1 for t in qb_by_hash.values()
                    if t.get("state") == "queuedDL" and float(t.get("progress", 0) or 0) < 0.02
                )

            if (pool_reserved_bytes + need_bytes > reserved_cap_bytes) or (queued_cnt >= max_queued_dl):
                continue

            if self.exclude_bad_formats and self.passkey:
                try:
                    t_raw_chk = qb.fetch_torrent(tid, self.passkey)
                except Exception:
                    t_raw_chk = None
                if t_raw_chk and not _has_supported_media_in_torrent(t_raw_chk):
                    db.execute(
                        "UPDATE candidates SET verdict='skip', reason='unsupported_disc_format', decided_at=? WHERE torrent_id=?",
                        (now8().isoformat(), tid),
                    )
                    db.commit()
                    logger.info(f"[rss_picker] 跳过原盘/无单视频文件种子 id={tid}: {title[:55]}")
                    continue

            skip_idxs = partial_skip_map.get(tid) or []
            h, st = qb.add_torrent(tid, self.passkey, ["picker", "picker-hold"], savepath=self.save_path, stopped=bool(skip_idxs))
            if not h:
                logger.warning(f"[rss_picker] 添加种子失败 id={tid}: {st}")
                if "409" in str(st) or "invalid torrent" in str(st):
                    db.execute("UPDATE candidates SET verdict='skip', reason=?, decided_at=? WHERE torrent_id=?", (str(st)[:60], now8().isoformat(), tid))
                    db.commit()
                continue
            if skip_idxs:
                qb.set_file_priority(h, skip_idxs, 0)
                qb.start_torrent(h)
                logger.info(f"[rss_picker] 大包仅勾选缺集下载 (跳过已有 {len(skip_idxs)} 个文件，实下 {size_gb:.2f}G): {title[:50]}")

            cur_iso = now8().isoformat()
            db.execute(
                "UPDATE candidates SET verdict='comparing', reason='pool_admitted', decided_at=?, qb_hash=? WHERE torrent_id=?",
                (cur_iso, h.lower(), tid),
            )
            db.execute(
                "UPDATE ledger SET admit_cost=admit_cost+?, admitted=admitted+1 WHERE date=?",
                (size_gb, d_str),
            )
            cost_used += size_gb
            pool_bytes += size_b
            pool_reserved_bytes += size_b
            comparing_reserved_bytes += size_b
            effective_free_gb -= size_gb
            best_comparing_score[gk] = max(best_comparing_score.get(gk, -1), sc)
            qb_by_hash[h.lower()] = {
                "hash": h,
                "size": size_b,
                "tags": "picker, picker-hold",
                "progress": 0,
                "state": "queuedDL",
                "added_on": int(time.time()),
            }
            summary["admitted"] += 1
            logger.info(f"[rss_picker] 入池下载 ({r['media_class']} | S:{seeders_val} | {size_gb:.2f}G): {title[:55]}")
        db.commit()

    def _abort_unstarted_inferior_in_group(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        qb_by_hash: Dict[str, Dict[str, Any]],
        group_key: str,
        new_score: int,
        summary: Dict[str, Any],
    ) -> Tuple[int, int]:
        """同组已有低分但进度 < 5% 的 comparing 种子，被更高分新种直接抢占替换"""
        rows = db.execute(
            "SELECT torrent_id, qb_hash, quality_score, title FROM candidates WHERE group_key=? AND verdict IN ('comparing','admitted') AND qb_hash IS NOT NULL",
            (group_key,),
        ).fetchall()
        freed_act = 0
        freed_res = 0
        cur_iso = now8().isoformat()
        for r in rows:
            if int(r["quality_score"] or 0) >= new_score:
                continue
            h_low = str(r["qb_hash"]).lower()
            qt = qb_by_hash.get(h_low)
            if not qt or float(qt.get("progress", 0) or 0) >= 0.05:
                continue
            freed_act += _torrent_actual_bytes(qt)
            freed_res += int(qt.get("size") or 0)
            qb.delete_torrents([qt["hash"]], delete_files=True)
            qb_by_hash.pop(h_low, None)
            db.execute(
                "UPDATE candidates SET verdict='eliminated', reason='lost_comparison_preempted', decided_at=? WHERE torrent_id=?",
                (cur_iso, r["torrent_id"]),
            )
            summary["eliminated"] += 1
            logger.info(f"[rss_picker] 同组更高分入池，提前替换未下载低分版: {(r['title'] or '')[:45]}")
        if freed_res > 0:
            db.commit()
        return freed_act, freed_res

    def _evict_seeding_for_space(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        qb_by_hash: Dict[str, Dict[str, Any]],
        need_bytes: int,
        summary: Dict[str, Any],
    ) -> int:
        """高水位优先清理已上传完在保种的旧种子，立即释放磁盘真实空间"""
        cands: List[Tuple[float, Dict[str, Any]]] = []
        for t in qb_by_hash.values():
            tags = _parse_qb_tags(t)
            if "picker-seeding" in tags:
                cands.append((float(t.get("completion_on") or t.get("added_on") or 0), t))
        if not cands:
            return 0
        cands.sort(key=lambda x: x[0])
        freed = 0
        cur_iso = now8().isoformat()
        for _, t in cands:
            h_low = t["hash"].lower()
            sz = _torrent_actual_bytes(t)
            qb.delete_torrents([t["hash"]], delete_files=True)
            qb_by_hash.pop(h_low, None)
            db.execute(
                "UPDATE candidates SET verdict='done', reason='pool_fifo_seed_evicted', decided_at=? WHERE LOWER(qb_hash)=?",
                (cur_iso, h_low),
            )
            summary["evicted"] += 1
            summary["seed_completed"] += 1
            freed += sz
            logger.info(f"[rss_picker] 高水位提前结束保种释放空间: {t.get('name', '')[:45]}")
            if freed >= need_bytes:
                break
        if freed > 0:
            db.commit()
        return freed

    @staticmethod
    def _rapid_wait_start_ts(t: Dict[str, Any], decided_at_str: Optional[str]) -> float:
        if decided_at_str:
            try:
                dt = datetime.fromisoformat(str(decided_at_str))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=TZ8)
                return dt.timestamp()
            except Exception:
                pass
        comp_on = float(t.get("completion_on") or 0)
        if comp_on > 0:
            return comp_on
        return float(t.get("added_on") or 0)

    def _fifo_evict_rapid_wait(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        qb_by_hash: Dict[str, Dict[str, Any]],
        need_bytes: int,
        summary: Dict[str, Any],
        reason: str = "pool_fifo_evicted",
        min_wait_hours: float = 0.0,
    ) -> Tuple[int, int]:
        """高水位提前出池：优先把试秒传失败次数最多、入池最早的 rapid_wait 唤醒进入上传队列（受 min_wait_hours 保护）"""
        ready_count = sum(1 for t in qb_by_hash.values() if "picker-ready" in _parse_qb_tags(t))
        if ready_count >= 8:
            return 0, 0
        probe_rows = db.execute(
            "SELECT LOWER(qb_hash) AS h, COALESCE(probe_count, 0) AS pcnt, decided_at FROM candidates WHERE qb_hash IS NOT NULL"
        ).fetchall()
        probe_meta = {str(r["h"]): (int(r["pcnt"] or 0), r["decided_at"]) for r in probe_rows}

        now_ts = time.time()
        min_wait_sec = max(0.0, float(min_wait_hours)) * 3600.0
        candidates: List[Tuple[int, float, Dict[str, Any]]] = []
        for t in qb_by_hash.values():
            if float(t.get("progress", 0) or 0) < 1.0:
                continue
            tags = _parse_qb_tags(t)
            if any(x.startswith("picker-wait-") for x in tags):
                h_low = t["hash"].lower()
                pcnt, decided_str = probe_meta.get(h_low, (0, None))
                wait_start = self._rapid_wait_start_ts(t, decided_str)
                if min_wait_sec > 0 and (wait_start <= 0 or (now_ts - wait_start) < min_wait_sec or pcnt < 2):
                    continue
                candidates.append((-pcnt, wait_start or float(t.get("added_on", 0) or 0), t))
        if not candidates:
            return 0, 0
        candidates.sort(key=lambda x: (x[0], x[1]))

        freed_sync = 0
        woken_bytes = 0
        for _, _, t in candidates:
            if ready_count >= 8:
                break
            h_low = t["hash"].lower()
            act_sz = _torrent_actual_bytes(t)
            st = self._wake_single_torrent(qb, db, t, None, reason, summary=summary)
            summary["evicted"] += 1
            summary["woken"] += 1
            woken_bytes += int(t.get("size", 0) or 0)
            if st == "deleted":
                qb_by_hash.pop(h_low, None)
                freed_sync += act_sz
            else:
                ready_count += 1
            if (freed_sync + woken_bytes) >= need_bytes:
                break
        return freed_sync, woken_bytes

    def _evict_completed_comparing_for_space(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        qb_by_hash: Dict[str, Dict[str, Any]],
        need_bytes: int,
        summary: Dict[str, Any],
    ) -> Tuple[int, int]:
        """无 rapid_wait 可排空且池满时，对已完成下载且等待 >= 半程对比窗的最老 comparing 组提前裁决释空"""
        comp_rows = db.execute(
            "SELECT * FROM candidates WHERE verdict IN ('comparing','admitted') AND qb_hash IS NOT NULL"
        ).fetchall()
        by_group: Dict[str, List[sqlite3.Row]] = {}
        for r in comp_rows:
            by_group.setdefault(r["group_key"], []).append(r)

        cur_dt = now8()
        min_early_h = min(self.compare_window_hours, max(1.0, self.compare_window_hours * 0.5))
        eligible: List[Tuple[datetime, str, List[sqlite3.Row], sqlite3.Row, Dict[str, Any], List[sqlite3.Row]]] = []

        for gk, members in by_group.items():
            anchor_times: List[datetime] = []
            scored: List[Tuple[Tuple[int, int, int], sqlite3.Row, Optional[Dict[str, Any]]]] = []
            for m in members:
                ts_str = m["first_seen_at"] or m["pub_time"]
                try:
                    dt = datetime.fromisoformat(ts_str)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=TZ8)
                    anchor_times.append(dt)
                except Exception:
                    pass
                h = str(m["qb_hash"] or "").lower()
                qt = qb_by_hash.get(h)
                prog = float(qt.get("progress", 0) or 0) if qt else 0.0
                done_flag = 1 if prog >= 1.0 else 0
                sc = int(m["quality_score"] or score_candidate(m["title"], m["size_bytes"], m["media_class"], self.domestic_prefer))
                scored.append(((sc, done_flag, int(m["size_bytes"] or 0)), m, qt))

            if not anchor_times or not scored:
                continue
            group_start = min(anchor_times)
            if (cur_dt - group_start).total_seconds() / 3600.0 < min_early_h:
                continue
            scored.sort(key=lambda x: x[0], reverse=True)
            winner = scored[0][1]
            winner_qt = scored[0][2]
            if not winner_qt or float(winner_qt.get("progress", 0) or 0) < 1.0:
                continue
            eligible.append((group_start, gk, members, winner, winner_qt, [x[1] for x in scored[1:]]))

        if not eligible:
            return 0, 0
        eligible.sort(key=lambda x: x[0])

        freed_act = 0
        freed_res = 0
        for _, gk, _, winner, winner_qt, losers in eligible:
            before_act = sum(_torrent_actual_bytes(t) for t in qb_by_hash.values())
            before_res = sum(int(t.get("size") or 0) for t in qb_by_hash.values())
            self._finalize_group_winner(qb, db, gk, winner, losers, winner_qt, qb_by_hash, summary)
            after_act = sum(_torrent_actual_bytes(t) for t in qb_by_hash.values())
            after_res = sum(int(t.get("size") or 0) for t in qb_by_hash.values())
            freed_act += max(0, before_act - after_act)
            freed_res += max(0, before_res - after_res)
            summary["evicted"] += 1
            logger.info(f"[rss_picker] 缓冲池满载，提前裁决已完成对比组释放空间: {winner['title'][:45]}")
            if freed_act >= need_bytes:
                break
        return freed_act, freed_res

    def _preempt_lowest_queued_dl(
        self,
        qb: QbClient,
        db: sqlite3.Connection,
        qb_by_hash: Dict[str, Dict[str, Any]],
        new_sc: int,
        new_seeders: int,
        best_comparing_score: Dict[str, int],
        summary: Dict[str, Any],
    ) -> Optional[Tuple[int, int]]:
        """当排队槽位或队列总重已满时，高分/高做种新种抢占 0% 排队的低分旧种（退回 pending）"""
        rows = db.execute(
            "SELECT torrent_id, qb_hash, group_key, quality_score, seeders, title FROM candidates WHERE verdict IN ('comparing','admitted') AND qb_hash IS NOT NULL"
        ).fetchall()
        row_by_h = {str(r["qb_hash"]).lower(): r for r in rows}

        victims: List[Tuple[int, int, str, Dict[str, Any], Optional[sqlite3.Row]]] = []
        for h_low, t in qb_by_hash.items():
            if t.get("state") != "queuedDL" or float(t.get("progress", 0) or 0) >= 0.02:
                continue
            r = row_by_h.get(h_low)
            v_sc = int(r["quality_score"] or 0) if r else 0
            v_sd = int(r["seeders"] or 0) if r else int(t.get("num_seeds") or 0)
            if (new_sc, new_seeders) > (v_sc, v_sd):
                victims.append((v_sc, v_sd, h_low, t, r))
        if not victims:
            return None

        victims.sort(key=lambda x: (x[0], x[1]))
        v_sc, v_sd, h_low, qt, r = victims[0]
        act_b = _torrent_actual_bytes(qt)
        res_b = int(qt.get("size") or 0)
        qb.delete_torrents([qt["hash"]], delete_files=True)
        qb_by_hash.pop(h_low, None)
        if r is not None:
            db.execute(
                "UPDATE candidates SET verdict='pending', reason='queued_preempted', qb_hash=NULL WHERE torrent_id=?",
                (r["torrent_id"],),
            )
            gk = r["group_key"]
            rem = db.execute(
                "SELECT MAX(COALESCE(quality_score, 0)) FROM candidates WHERE group_key=? AND verdict IN ('comparing','admitted') AND torrent_id!=?",
                (gk, r["torrent_id"]),
            ).fetchone()[0]
            if rem is None:
                best_comparing_score.pop(gk, None)
            else:
                best_comparing_score[gk] = int(rem)
            db.commit()
        summary["evicted"] += 1
        logger.info(f"[rss_picker] 高优新种 ({new_sc}分/S:{new_seeders}) 抢占 0% 排队槽位 ({v_sc}分/S:{v_sd}): {(qt.get('name') or '')[:45]}")
        return act_b, res_b

    # ========== Web UI 接口方法 ==========

    def get_status(self) -> Dict[str, Any]:
        qb_pool_bytes = 0
        qb_reserved_bytes = 0
        qb_counts = {"comparing": 0, "rapid_wait": 0, "ready": 0, "seeding": 0, "stalled": 0, "downloading": 0}
        try:
            qb = self._make_qb()
            for t in qb.all_torrents():
                if not self._is_pool_torrent(t):
                    continue
                qb_pool_bytes += _torrent_actual_bytes(t)
                qb_reserved_bytes += int(t.get("size", 0) or 0)
                tags = _parse_qb_tags(t)
                prog = float(t.get("progress", 0) or 0)
                if prog < 1.0:
                    qb_counts["downloading"] += 1
                if "picker-hold" in tags:
                    qb_counts["comparing"] += 1
                elif any(x.startswith("picker-wait-") for x in tags):
                    qb_counts["rapid_wait"] += 1
                elif "picker-ready" in tags:
                    qb_counts["ready"] += 1
                elif "picker-seeding" in tags:
                    qb_counts["seeding"] += 1
        except Exception as e:
            logger.debug(f"[rss_picker] 状态查询 qB 异常: {e}")

        with self._connect_db() as db:
            verdict_rows = db.execute(
                "SELECT verdict, count(*) as cnt FROM candidates GROUP BY verdict"
            ).fetchall()
            counts = {r["verdict"]: r["cnt"] for r in verdict_rows}
            locked_cnt = db.execute("SELECT count(*) FROM locked_groups").fetchone()[0]
            d_str = now8().strftime("%Y-%m-%d")
            leg = db.execute(
                "SELECT admit_cost, admitted, COALESCE(real_upload_gb,0) AS real_upload_gb, "
                "COALESCE(real_upload_count,0) AS real_upload_count, "
                "COALESCE(rapid_upload_gb,0) AS rapid_upload_gb, "
                "COALESCE(rapid_upload_count,0) AS rapid_upload_count "
                "FROM ledger WHERE date=?",
                (d_str,),
            ).fetchone()
            today_gb = round(float(leg["admit_cost"]), 2) if leg else 0.0
            today_cnt = int(leg["admitted"]) if leg else 0
            today_real_upload_gb = round(float(leg["real_upload_gb"]), 2) if leg else 0.0
            today_real_upload_count = int(leg["real_upload_count"]) if leg else 0
            today_rapid_upload_gb = round(float(leg["rapid_upload_gb"]), 2) if leg else 0.0
            today_rapid_upload_count = int(leg["rapid_upload_count"]) if leg else 0
            recent_rows = db.execute(
                "SELECT date, COALESCE(admit_cost,0) AS admit_cost, COALESCE(admitted,0) AS admitted, "
                "COALESCE(real_upload_gb,0) AS real_upload_gb, COALESCE(real_upload_count,0) AS real_upload_count, "
                "COALESCE(rapid_upload_gb,0) AS rapid_upload_gb, COALESCE(rapid_upload_count,0) AS rapid_upload_count "
                "FROM ledger ORDER BY date DESC LIMIT 7"
            ).fetchall()
            recent_daily_uploads = [
                {
                    "date": r["date"],
                    "real_upload_gb": round(float(r["real_upload_gb"]), 2),
                    "real_upload_count": int(r["real_upload_count"]),
                    "rapid_upload_gb": round(float(r["rapid_upload_gb"]), 2),
                    "rapid_upload_count": int(r["rapid_upload_count"]),
                    "admitted_gb": round(float(r["admit_cost"]), 2),
                    "admitted_count": int(r["admitted"]),
                }
                for r in recent_rows
            ]

        return {
            "enabled": self.enabled,
            "dry_run": self.dry_run,
            "running": self._run_lock.locked(),
            "poll_interval_min": self.poll_interval_min,
            "pre_compare_wait_hours": self.pre_compare_wait_hours,
            "compare_window_hours": self.compare_window_hours,
            "min_seed_hours": self.min_seed_hours,
            "foreign_hot_min_snatched": self.foreign_hot_min_snatched,
            "foreign_hot_delay_hours": self.foreign_hot_delay_hours,
            "pending_expire_hours": self.pending_expire_hours,
            "foreign_delay_hours": self.foreign_delay_hours,
            "rapid_probe_interval_hours": self.rapid_probe_interval_hours,
            "rapid_pressure_max_probes": self.rapid_pressure_max_probes,
            "pool_high_watermark_pct": self.pool_high_watermark_pct,
            "min_rapid_wait_hours": self.min_rapid_wait_hours,
            "comparing_pool_max_pct": self.comparing_pool_max_pct,
            "emya_dedup_enabled": self.emya_dedup_enabled,
            "emya_api_url": self.emya_api_url,
            "has_emya_api_key": bool(self.emya_api_key),
            "domestic_delay_hours": self.domestic_delay_hours,
            "domestic_prefer": self.domestic_prefer,
            "max_torrent_size_gb": self.max_torrent_size_gb,
            "max_tv_size_gb": self.max_tv_size_gb,
            "max_movie_webdl_gb": self.max_movie_webdl_gb,
            "exclude_bad_formats": self.exclude_bad_formats,
            "min_free_left_hours": self.min_free_left_hours,
            "max_partial_pack_gb": self.max_partial_pack_gb,
            "solo_excluded_delay_hours": self.solo_excluded_delay_hours,
            "stall_abort_hours": self.stall_abort_hours,
            "min_dl_speed_kbps": self.min_dl_speed_kbps,
            "min_seeders": self.min_seeders,
            "pool_cap_gb": self.pool_cap_gb,
            "disk_reserve_gb": self.disk_reserve_gb,
            "pool_used_gb": round(qb_pool_bytes / (1024 ** 3), 2),
            "pool_reserved_gb": round(qb_reserved_bytes / (1024 ** 3), 2),
            "disk_free_gb": round(self._disk_free_gb(), 2),
            "today_admitted_gb": today_gb,
            "today_admitted_count": today_cnt,
            "today_real_upload_gb": today_real_upload_gb,
            "today_real_upload_count": today_real_upload_count,
            "today_rapid_upload_gb": today_rapid_upload_gb,
            "today_rapid_upload_count": today_rapid_upload_count,
            "recent_daily_uploads": recent_daily_uploads,
            "daily_download_budget_gb": self.daily_download_budget_gb,
            "locked_groups_count": locked_cnt,
            "qb_counts": qb_counts,
            "db_counts": counts,
            "site_base_url": self.site_base_url,
            "has_passkey": bool(self.passkey),
            "has_cookie": bool(self.get_cookie()),
            "last_run_at": self._last_run_at,
            "last_summary": self._last_summary,
            "history": self._history[:10],
        }

    def get_pool_items(self) -> List[Dict[str, Any]]:
        qb = self._make_qb()
        torrents = qb.all_torrents()
        hashes = [t["hash"].lower() for t in torrents if t.get("hash")]
        meta_map: Dict[str, sqlite3.Row] = {}
        if hashes:
            with self._connect_db() as db:
                placeholders = ",".join("?" * len(hashes))
                for r in db.execute(
                    f"SELECT * FROM candidates WHERE LOWER(qb_hash) IN ({placeholders})", tuple(hashes)
                ).fetchall():
                    meta_map[str(r["qb_hash"]).lower()] = r

        now_ts = time.time()
        items: List[Dict[str, Any]] = []
        for t in torrents:
            h = t["hash"].lower()
            tags = _parse_qb_tags(t)
            is_pool = self._is_pool_torrent(t)
            is_manual = not is_pool
            m = meta_map.get(h)
            stage = "manual" if is_manual else "other"
            wait_left_hours: Optional[float] = None
            if "picker-hold" in tags:
                stage = "comparing"
            elif any(x.startswith("picker-wait-") for x in tags):
                stage = "rapid_wait"
                try:
                    wt = min(int(x.split("-")[-1]) for x in tags if x.startswith("picker-wait-"))
                    wait_left_hours = round(max(0.0, (wt - now_ts) / 3600.0), 1)
                except ValueError:
                    pass
            elif "picker-ready" in tags:
                stage = "ready"
            elif "picker-seeding" in tags:
                stage = "seeding"
                base_s_ts = float(t.get("completion_on") or t.get("added_on") or 0)
                done_s_h = ((now_ts - base_s_ts) / 3600.0) if base_s_ts > 0 else 0.0
                wait_left_hours = round(max(0.0, self.min_seed_hours - done_s_h), 1)

            from .subscriptions import format_display_title

            raw_name = t.get("name", "")
            clean_en = re.sub(r"^\[[^\]]+\]\.", "", raw_name).replace(".", " ")
            fallback_gk = compute_group_key(clean_en, "", "tv")
            fallback_mc = "domestic_tv" if re.search(r"MaxPlus|QHstudIo|AilMWeb|HDRVivid", raw_name, re.I) else "foreign"
            fallback_sc = score_candidate(clean_en, int(t.get("size", 0) or 0), fallback_mc, self.domestic_prefer)
            raw_title = m["title"] if m else raw_name
            desc_txt = (m["desc_text"] if m and "desc_text" in m.keys() else "") or ""
            disp_title, cn_title = format_display_title(raw_name=raw_name, desc_text=desc_txt, title=raw_title)
            items.append(
                {
                    "hash": t["hash"],
                    "torrent_id": m["torrent_id"] if m else None,
                    "name": raw_name,
                    "title": raw_title,
                    "display_title": disp_title,
                    "cn_title": cn_title,
                    "is_sub": ("picker-sub" in tags),
                    "is_manual": is_manual,
                    "save_path": str(t.get("save_path") or ""),
                    "group_key": (m["group_key"] if m and m["group_key"] else fallback_gk),
                    "media_class": (m["media_class"] if m and m["media_class"] else fallback_mc),
                    "quality_score": (m["quality_score"] if m and m["quality_score"] else fallback_sc),
                    "stage": stage,
                    "wait_left_hours": wait_left_hours,
                    "probe_count": int(m["probe_count"] or 0) if m and "probe_count" in m.keys() else 0,
                    "last_probe_result": (m["last_probe_result"] if m and "last_probe_result" in m.keys() else None),
                    "last_probe_at": (m["last_probe_at"] if m and "last_probe_at" in m.keys() else None),
                    "next_probe_hours": (
                        round(max(0.0, (float(m["next_probe_ts"] or 0) - now_ts) / 3600.0), 1)
                        if m and "next_probe_ts" in m.keys() and float(m["next_probe_ts"] or 0) > 0
                        else 0.0
                    ),
                    "state": t.get("state", ""),
                    "progress": round(float(t.get("progress", 0) or 0) * 100, 1),
                    "size_gb": round(float(t.get("size", 0) or 0) / (1024 ** 3), 2),
                    "actual_gb": round(_torrent_actual_bytes(t) / (1024 ** 3), 2),
                    "dlspeed_mb": round(float(t.get("dlspeed", 0) or 0) / (1024 ** 2), 2),
                    "upspeed_mb": round(float(t.get("upspeed", 0) or 0) / (1024 ** 2), 2),
                    "uploaded_gb": round(float(t.get("uploaded", 0) or 0) / (1024 ** 3), 2),
                    "ratio": round(float(t.get("ratio", 0) or 0), 2),
                    "num_seeds": int(t.get("num_seeds", 0) or 0),
                    "added_on": int(t.get("added_on", 0) or 0),
                    "tags": tags,
                }
            )
        items.sort(key=lambda x: (x["group_key"], -x["quality_score"], -x["added_on"]))
        return items

    def get_candidates(self, verdict: str = "", search: str = "", page: int = 1, page_size: int = 25) -> Dict[str, Any]:
        where = ["1=1"]
        params: List[Any] = []
        if verdict:
            where.append("verdict=?")
            params.append(verdict)
        if search:
            where.append("(title LIKE ? OR group_key LIKE ? OR desc_text LIKE ?)")
            kw = f"%{search}%"
            params.extend([kw, kw, kw])
        sql_w = " AND ".join(where)
        with self._connect_db() as db:
            total = db.execute(f"SELECT count(*) FROM candidates WHERE {sql_w}", tuple(params)).fetchone()[0]
            offset = max(0, (page - 1) * page_size)
            rows = db.execute(
                f"SELECT torrent_id,title,desc_text,size_bytes,free,seeders,snatched,pub_time,group_key,verdict,reason,media_class,category,free_left_hours,quality_score,decided_at FROM candidates WHERE {sql_w} ORDER BY COALESCE(first_seen_at, pub_time) DESC, torrent_id DESC LIMIT ? OFFSET ?",
                tuple(params + [page_size, offset]),
            ).fetchall()
        from .subscriptions import format_display_title

        out_items: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            disp_t, cn_t = format_display_title(desc_text=d.get("desc_text") or "", title=d.get("title") or "")
            d["display_title"] = disp_t
            d["cn_title"] = cn_t
            out_items.append(d)
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": out_items,
        }

    def _reset_monitor_processed_for_torrent(self, qb_hash: str, t: Dict[str, Any]) -> None:
        """清除监控器与处理器中该种子的已处理/跳过缓存，确保手动点立即上传可重新触发入库。"""
        h_low = qb_hash.lower()
        t_name = str(t.get("name") or "")
        try:
            from ...web.services.state import get_state_manager
            sm = get_state_manager()
            monitors = sm.get_downloader_monitors() or []
            for mon in monitors:
                for th in list(getattr(mon, "_processed_torrents", set())):
                    if str(th).lower() == h_low:
                        mon._processed_torrents.discard(th)
                for fp in list(getattr(mon, "_processed_files", set())):
                    if t_name and t_name in str(fp):
                        mon._processed_files.discard(fp)
                for fp in list(getattr(mon, "_upload_completed_files", set())):
                    if t_name and t_name in str(fp):
                        mon._upload_completed_files.discard(fp)
            vh = self.video_handler or sm.get_video_handler()
            if vh is not None:
                for attr in ("_uploaded_files", "_failed_files", "_processing_files", "_queued_files"):
                    col = getattr(vh, attr, None)
                    if isinstance(col, set):
                        for fp in list(col):
                            if t_name and t_name in str(fp):
                                col.discard(fp)
                    elif isinstance(col, dict):
                        for fp in list(col.keys()):
                            if t_name and t_name in str(fp):
                                col.pop(fp, None)
        except Exception as e:
            logger.debug(f"[rss_picker] 清理监控缓存异常: {e}")

    def manual_action(self, qb_hash: str, action: str) -> Dict[str, Any]:
        qb = self._make_qb()
        torrents = [t for t in qb.all_torrents() if t.get("hash", "").lower() == qb_hash.lower()]
        if not torrents:
            return {"success": False, "message": "qBittorrent 中未找到该种子"}
        t = torrents[0]
        is_manual = not self._is_pool_torrent(t)
        with self._connect_db() as db:
            if action == "wake":
                if is_manual:
                    raw_name = str(t.get("name") or "")
                    is_dom = bool(re.search(r"MaxPlus|QHstudIo|AilMWeb|HDRVivid", raw_name, re.I)) or (
                        bool(re.search(r"[一-鿿]", raw_name))
                        and not re.search(r"(?:HMAX|HBO|BBC|HULU|PCOK|SHOWTIME|ATVP|AMZN|NF)", raw_name, re.I)
                    )
                    add_tags = ["picker-manual", "picker-ready", "picker-bypass-emya"]
                    if is_dom:
                        add_tags.append("picker-wash")
                    qb.add_tags(t["hash"], add_tags)
                    self._reset_monitor_processed_for_torrent(t["hash"], t)
                    prog = float(t.get("progress", 0) or 0)
                    msg = (
                        f"已触发立即上传（5秒内开始整理上传）: {raw_name[:40]}"
                        if prog >= 1.0
                        else f"已标记为下完立即上传（绕过查重）: {raw_name[:40]}"
                    )
                    return {"success": True, "message": msg}
                self._wake_single_torrent(qb, db, t, None, "manual_wake")
                self._reset_monitor_processed_for_torrent(t["hash"], t)
                return {"success": True, "message": f"已立即唤醒出池上传: {t.get('name', '')[:40]}"}
            if action == "eliminate":
                qb.delete_torrents([t["hash"]], delete_files=True)
                db.execute(
                    "UPDATE candidates SET verdict='eliminated', reason='manual_delete', decided_at=? WHERE LOWER(qb_hash)=?",
                    (now8().isoformat(), qb_hash.lower()),
                )
                try:
                    db.execute(
                        "UPDATE subscription_hits SET status='failed' WHERE LOWER(qb_hash)=?",
                        (qb_hash.lower(),),
                    )
                except Exception:
                    pass
                db.commit()
                return {"success": True, "message": f"已删除种子及文件: {t.get('name', '')[:40]}"}
            if action == "set_winner":
                row = db.execute("SELECT * FROM candidates WHERE LOWER(qb_hash)=?", (qb_hash.lower(),)).fetchone()
                if not row:
                    return {"success": False, "message": "候选库中未找到该种子记录"}
                gk = row["group_key"]
                others = db.execute(
                    "SELECT * FROM candidates WHERE group_key=? AND torrent_id!=? AND verdict IN ('comparing','admitted')",
                    (gk, row["torrent_id"]),
                ).fetchall()
                pool_map = {x["hash"].lower(): x for x in qb.all_torrents() if self._is_pool_torrent(x)}
                dummy_summary: Dict[str, Any] = {"eliminated": 0, "winners": 0}
                self._finalize_group_winner(qb, db, gk, row, others, t, pool_map, dummy_summary)
                return {
                    "success": True,
                    "message": f"已设为组冠军（淘汰 {dummy_summary['eliminated']} 个版本）",
                }
        return {"success": False, "message": f"未知操作: {action}"}

    # ===== 影视订阅管理接口 =====

    def search_tmdb(self, query: str) -> List[Dict[str, Any]]:
        from .subscriptions import search_tmdb_media
        tc = self._get_tmdb_client()
        return search_tmdb_media(tc, query)

    def get_tmdb_detail(self, tmdb_id: int, media_type: str = "tv") -> Dict[str, Any]:
        from .subscriptions import fetch_tmdb_detail
        tc = self._get_tmdb_client()
        return fetch_tmdb_detail(tc, tmdb_id, media_type)

    def list_subscriptions(self) -> List[Dict[str, Any]]:
        from .subscriptions import list_subscriptions
        with self._connect_db() as db:
            return list_subscriptions(db)

    def get_subscription(self, sub_id: int) -> Optional[Dict[str, Any]]:
        from .subscriptions import get_subscription
        with self._connect_db() as db:
            return get_subscription(db, sub_id)

    def create_subscription(self, data: Dict[str, Any]) -> Dict[str, Any]:
        from .subscriptions import create_subscription
        with self._connect_db() as db:
            return create_subscription(db, data)

    def update_subscription(self, sub_id: int, patch: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        from .subscriptions import update_subscription
        with self._connect_db() as db:
            return update_subscription(db, sub_id, patch)

    def delete_subscription(self, sub_id: int) -> bool:
        from .subscriptions import delete_subscription
        with self._connect_db() as db:
            return delete_subscription(db, sub_id)

    def get_subscription_hits(self, sub_id: int) -> List[Dict[str, Any]]:
        from .subscriptions import get_subscription_hits
        with self._connect_db() as db:
            return get_subscription_hits(db, sub_id)

    def search_site_preview(self, query: str) -> List[Dict[str, Any]]:
        from .subscriptions import search_site_torrents, format_display_title
        cookie = self.get_cookie()
        if not self.site_base_url:
            raise ValueError("尚未配置站点地址 site_base_url")
        if not cookie:
            raise ValueError("尚未配置站点 Cookie")
        rows = search_site_torrents(cookie, self.site_base_url, query)
        out: List[Dict[str, Any]] = []
        for r in rows[:40]:
            disp, cn = format_display_title(desc_text=r.get("desc_text") or "", title=r.get("title") or "")
            out.append(
                {
                    "torrent_id": r["id"],
                    "title": r["title"],
                    "display_title": disp,
                    "cn_title": cn,
                    "size_gb": round(float(r.get("size_bytes") or 0) / (1024 ** 3), 2),
                    "free": bool(r.get("free")),
                    "seeders": int(r.get("seeders") or 0),
                    "category": r.get("category") or "tv",
                    "media_class": r.get("media_class") or "foreign",
                    "group_key": r.get("group_key") or "",
                    "pub_time": r["pub"].isoformat() if hasattr(r.get("pub"), "isoformat") else str(r.get("pub") or ""),
                }
            )
        return out

    def run_subscription_search(self, sub_id: Optional[int] = None) -> Dict[str, Any]:
        from .subscriptions import run_subscriptions_cycle, sync_subscription_hit_statuses
        qb = self._make_qb()
        with self._connect_db() as db:
            pool_torrents = [t for t in qb.all_torrents() if self._is_pool_torrent(t)]
            qb_by_hash = {t["hash"].lower(): t for t in pool_torrents if t.get("hash")}
            res = run_subscriptions_cycle(
                self, qb, db, qb_by_hash,
                polled_items=None,
                target_sub_id=sub_id,
                force_site_search=True,
            )
            sync_subscription_hit_statuses(db, qb_by_hash)
            return res
