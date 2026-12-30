"""
Module for extracting metadata from video files and generating new names.
"""

import os
import re
import logging
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union, Set

from jinja2 import Template
from ..tmdb_client import TMDBClient
from ..filename_parser import FilenameParser
from ..filename_parser.parser import _is_chinese_show_dir
from ...utils.llm_translator import LLMTranslator
from ...utils.cache import ThreadSafeLRUCache

# 搜索空结果的短时缓存时长（秒）：识别失败的搜索词短时间内不会变，
# 避免同词被多个文件反复重试打爆 TMDB 限速；到期后自动失效可重试
_SEARCH_EMPTY_TTL = 600

# 集数容量校验最多探测的候选数（每个候选一次 TMDB 详情请求，命中缓存后为零成本）：
# 同名剧集候选通常不足 5 个，设上限只为防止异常搜索结果触发大量请求；
# 超出上限的候选视为「容量未知」，不剔除
_EPISODE_CAPACITY_PROBE_LIMIT = 8


def _config_bool(value) -> bool:
    """解析 ConfigParser 的布尔值（"False"/"0"/"" 字符串都是 truthy，
    必须显式转换），否则 enabled=False 的 Provider/模块被当启用。"""
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


from ..manual_rule_engine import ManualRuleEngine
from ..media_type_resolver import MediaTypeResolver

from .chinese_utils import decode_filename, roman_to_digit, chinese_to_digit
from .category_detector import (
    DEFAULT_RELEASE_GROUP_MAPPING,
    determine_category,
    determine_anime_subcategory,
)
from .path_builder import sanitize_filename, handle_file_conflict
from .part_marker import (
    PART_MARKER_RE as _PART_MARKER_RE,
    extract_part_label as _extract_part_label,
    inject_part_suffix as _inject_part_suffix,
    segment_part_search_candidates as _segment_part_search_candidates,
)

# 繁简转换支持
try:
    import zhconv

    ZHCONV_AVAILABLE = True
except ImportError:
    ZHCONV_AVAILABLE = False

logger = logging.getLogger(__name__)


def _extract_title_via_year_boundary(filename: str) -> str:
    """点号分隔规范命名的结构性标题提取（以 4 位年份为硬边界）。

    规律：'中文标题.英文标题.2023.1080p.24fps.SDR.H.264.8bit.DD5.1.'
    '内封字幕 {tmdb-123}.mkv' —— 第一个独立 4 位年份 token 之前是标题，
    之后全部是质量/来源/字幕标签。纯英文同样适用（'The.Matrix.'
    'Resurrections.2021.2160p...' → 'The Matrix Resurrections'）。
    不再依赖逐词黑名单反剥（24fps / Dovi.P5 / DTS-HD.MA5.1 / 特效字幕等
    新标签层出不穷），对规范点号命名是确定性一刀切。
    返回空串表示不适用（无年份/年份在首位），调用方走原逻辑。
    """
    if not filename:
        return ""
    stem = Path(str(filename)).stem
    parts = [p for p in stem.split(".") if p]
    for i, p in enumerate(parts):
        if re.fullmatch(r"\d{4}", p) and i > 0:
            # 标题段剔除独立季/集标记 token（S01E02/S01/E02），
            # 否则 "Swimming.Upstream.S01E02.2026..." 会带进标题
            title_parts = [
                t
                for t in parts[:i]
                if not re.match(r"(?i)^(?:S\d{1,2}E\d{1,4}|S\d{1,2}|E\d{1,4})$", t)
            ]
            _title = " ".join(title_parts).strip()
            # 方括号是双语片框架约定（"[第二十条].Article.20.2024..."），
            # 不是标题的一部分——剥离，避免 "[第二十条]" 整串被后续
            # 前缀发布组剥离逻辑误当空名清除
            _title = re.sub(r"[\[\]【】]", " ", _title)
            return re.sub(r"\s{2,}", " ", _title).strip()
    return ""


# 副标题分隔符：中文主名以这些字符结尾时，后面的外文/中文段是**有意副标题**
# （"第六感: B side" / "剧名 - 副标题"），不能当音译剥掉。
_SUBTITLE_SEPARATORS = (
    ":",
    "：",
    "-",
    "–",
    "—",
    "·",
    "|",
    "/",
    "\\",
    "、",
)


def _cn_part_ends_with_separator(parts) -> bool:
    """最后一个含中文的片段是否以分隔符结尾（后面是副标题）。"""
    for part in reversed(list(parts)):
        if re.search(r"[\u4e00-\u9fff]", part):
            return part.rstrip().endswith(_SUBTITLE_SEPARATORS)
    return False


def _strip_path_segment_spaces(path_str: str) -> str:
    """逐段去掉路径首尾空白（保留分隔符与段内空格）。

    命名模板里的占位符为空时会留下多余空格，如
    ``{show_name} {season_episode} {quality_tags}`` 的 quality_tags 为空时
    生成 ``第六感 S01E01 .mp4``（空格跑到扩展名前）；目录段同理
    （``Season 01 /``）。只去首尾空白，不动段内空格。
    """
    if not path_str:
        return path_str
    parts = re.split(r"([/\\])", path_str)
    out = []
    for part in parts:
        if part in ("/", "\\"):
            out.append(part)
            continue
        part = part.strip()
        # 模板已含 fileExt 时也会留空格（"剧名 S01E01 .mkv"）→ 收掉扩展名前空白
        part = re.sub(r"[ \t]+(?=\.[A-Za-z0-9]{1,8}$)", "", part)
        out.append(part)
    return "".join(out)


def _strip_trailing_transliteration(name: str) -> str:
    """中文标题 + 空格 + 外文音译副标题 → 仅保留中文主名。

    '砍人快乐 Freaky' → '砍人快乐'；'恶魔 அசுரன்' → '恶魔'；
    '星际旅行9：起义 Star Trek Insurrection' → '星际旅行9：起义'。
    判定：首个词含中文，且空格后**首字符**为外文脚本字母（拉丁/假名/谚文/
    泰米尔/西里尔）即视为音译副标题而剥离——"流浪地球 2"（数字开头）、
    "三体 黑暗森林"（中文开头）、"SPEC 特别篇：翔"（英文开头）、
    "头文字D"（无空格段）、演唱会（TMDB 收录整名）均不剥离；
    音译里混入的日文汉字（行方不明）也不会误判为中文标题。
    ⚙ 中文名以分隔符结尾（"; 副标题" / "- 副标题"）时后半段是有意副标，保留。
    返回原串表示无需剥离。
    """
    if not name or re.search(r"演唱会|音乐会|音樂會", name):
        return name
    fm = re.match(r"^([^\s]*[\u4e00-\u9fff][^\s]*?)\s+(\S.*)$", name)
    if not fm or len(fm.group(1)) < 2:
        return name
    # ⚙ 中文名以分隔符（冒号/横杠/间隔号）结尾时，后半段是**有意的副标题/副标**，
    # 而不是同一标题的外文音译——不能剥。
    # 线上案例：``第六感： B side`` 的 ``B side`` 是区分剧集的关键（TMDB 334553），
    # 剥成 ``第六感`` 后会命中同名的 2020 年综艺（108877），且年份 2026 报
    # 回入口年份也被首播年 2020 覆盖。
    if fm.group(1).rstrip().endswith(_SUBTITLE_SEPARATORS):
        return name
    if re.match(
        r"[A-Za-z\u0B00-\u0BFF\u3040-\u30FF\uAC00-\uD7AF\u0400-\u04FF]",
        fm.group(2)[0],
    ):
        return fm.group(1).strip()
    return name


def _alt_title_related(reference: str, *candidates: str) -> bool:
    """跨类型回退时，回退条目标题与文件名剧名的相关性校验

    tmdbid 标记文件只带 id 不带类型（且可能带陈旧/错误 id）：tv 详情 404 时
    回退 movie（反之亦然）。旧逻辑只验证「回退类型能取到详情」，不验证标题——
    错误 id 会把毫不相干的条目硬塞进来（[tmdbid-318051] 实为 2009 电影
    Homero Manzi，tv/318051 404 后回退 movie/318051，把「寒蝉鸣泣之时·礼」
    识别成 Homero Manzi 并改判 media_type）。仅在标题明显无关时返回 False：
    信息不足（任一为空）不拦截，保持旧行为；归一化后相同/包含/字符重叠比例
    ≥ 0.5 视为相关。多候选（title + original_title）任一相关即可。
    """
    if not reference:
        return True
    norm = lambda t: re.sub(
        r"\s+", " ", re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]", "", str(t).lower())
    ).strip()
    ref = norm(reference)
    if not ref:
        return True
    has_candidate = False
    for cand in candidates:
        c = norm(cand)
        if not c:
            continue
        has_candidate = True
        if c == ref or ref in c or c in ref:
            return True
        overlap = len(set(ref) & set(c))
        longer = max(len(ref), len(c))
        if longer > 0 and overlap / longer >= 0.5:
            return True
    # 所有候选都为空/无法比较 → 信息不足不拦截
    return not has_candidate


# 技术残留词（帧率/编码/音轨/清晰度/来源/色深等）：已由 _extract_keywords
# 提取进 quality_tags，不属于标题——应同时从 show_name 与搜索词中移除，
# 否则混合中英文件名（如 "上海正午2：上海骑士.Shanghai.Knights.2003."
# "1080p.24fps.SDR.H.264.8bit.DD5.1.内封字幕"）会把 24fps/H 264/DD5 1 等
# 残渣带进 TMDB 搜索词导致搜索失败
_TECH_RESIDUE_RE = re.compile(
    r"(?i)(?:[\._\s-]*"
    r"\b(?:2160p|1080p|720p|480p|360p|240p|4k|uhd|fhd|bluray|bdrip|hdrip|dvdrip|"
    r"web-dl|webrip|webdl|hdr10\+?|hdr|sdr|hevc|h265|h264|x265|x264|avc|mpeg4|"
    r"aac|eac3|ac3|dtshd|dts-hd|truehd|atmos|flac|opus|23\.976fps|24fps|25fps|"
    r"30fps|50fps|60fps|10bit|8bit|12bit|remux|hdtv|dv|quickio|dancho|dee-c|aao|"
    r"netflix|disney|hbo|amazon|prime|apple|itunes|disney\+)\b"
    r"|\bH\s*\.?\s*26[45]\b|"
    r"\b(?:AAC|DTS|DDP|DD|TrueHD)\s*\.?\s*[0-9]\s*\.?\s*[0-9]?\b|"
    r"\bDTS[\s-]?HD\s*\.?\s*M?A?[0-9]\s*\.?\s*[0-9]?\b|"
    r"\bMA?[0-9]\s*\.?\s*[0-9]?\b|"
    r"\bDovi\s*\.?\s*P?[0-9]?\b|\b[0-9]+\s*[Aa]udios?\b|"
    r"\b(?:5\.1|7\.1|TrueHD|Atmos|DD2\.0)\b|"
    r"(?:[\s._-]|^)-?HD\b"
    r")"
)
# 字幕/配音描述标签（内封字幕/特效字幕/中文字幕/国语配音/中字 等）：发布信息，非标题。
# 点号分隔转空格后标签常粘连成串（"内封字幕中文字幕特效字幕国语配音"），
# 故首标签前只需一个分隔符，后续标签允许无分隔符连续匹配
_SUBTITLE_TAG_RE = re.compile(
    r"(?i)(?:[\s._\-]|^)(?:"
    r"(?:内封|内嵌|内挂|外挂|软|硬|特效|烧录)?(?:中英|简繁|繁简|中文|英文|国语|粤语|双语|中|英)?字幕(?!组)"
    r"|(?:中字|英字|简中|繁中)"
    r"|(?:国|粤|英|日|韩|泰)语(?:配音|中字)"
    r")(?:"
    r"(?:内封|内嵌|内挂|外挂|软|硬|特效|烧录)?(?:中英|简繁|繁简|中文|英文|国语|粤语|双语|中|英)?字幕(?!组)"
    r"|(?:中字|英字|简中|繁中)"
    r"|(?:国|粤|英|日|韩|泰)语(?:配音|中字)"
    r")*"
)


def decode_filename(filename: str) -> str:
    """
    解码 URL 编码的文件名。

    Args:
        filename: 可能是 URL 编码的文件名

    Returns:
        str: 解码后的文件名
    """
    if not filename:
        return filename

    # 检测是否包含 URL 编码
    if not re.search(r"%[0-9A-Fa-f]{2}", filename):
        return filename

    try:
        decoded = urllib.parse.unquote(filename)
        # 处理双重编码
        if re.search(r"%[0-9A-Fa-f]{2}", decoded):
            decoded = urllib.parse.unquote(decoded)
        return decoded
    except Exception:
        return filename


# 媒体库根目录/合集目录等「伪剧名」词汇（父目录向上查找时跳过）
_LIBRARY_ROOT_WORDS = {
    "MOVIES",
    "MOVIE",
    "FILM",
    "FILMS",
    "TV",
    "TVS",
    "TVSHOWS",
    "TV-SHOWS",
    "SERIES",
    "ANIME",
    "DRAMA",
    "VIDEO",
    "VIDEOS",
    "MEDIA",
    "DOWNLOAD",
    "DOWNLOADS",
    "COMPLETE",
    "SEASON",
    "SPECIAL",
    "EXTRA",
    "EXTRAS",
    "OVA",
    "SP",
    "全集",
    "全季",
    "合集",
    "收藏",
    # 中文顶层分类目录（"影视资源/电影/G/" 的电影 / 动漫 / 电视剧 / 综艺等
    # 是分类，不是剧名；多级父目录向上补全时须跳过）
    "电影",
    "动漫",
    "动画",
    "剧集",
    "电视剧",
    "综艺",
    "纪录片",
    "音乐",
    "演唱会",
    "日番",
    "国漫",
    "美漫",
    "国产",
    # 地域/类型分类目录（"欧美剧/韩剧/日剧/" 等是分类不是剧名）
    "欧美剧",
    "美剧",
    "韩剧",
    "日剧",
    "港剧",
    "台剧",
    "泰剧",
    "陆剧",
    "华语剧",
    "华剧",
    "日漫",
    "韩漫",
    "美番",
    "日番剧",
    "动漫合集",
    "连续剧",
    # 库根目录名（无剧名文件向上补全时的最后一级兜底）
    "影视",
    "影视资源",
    "影视库",
    "媒体",
    "媒体库",
    "资源",
    "网盘",
    "备份",
}


# 剧集布局目录词（tv 候选可选的目录上下文）：命中任一即"用户按剧集语义
# 组织了目录"；电影类词（电影/MOVIES/FILM）不在此列，由电影目录硬规则单独处理
_TV_LAYOUT_WORDS = frozenset(
    {
        "动漫",
        "动画",
        "剧集",
        "电视剧",
        "综艺",
        "纪录片",
        "日番",
        "国漫",
        "美漫",
        "国产",
        "日漫",
        "韩漫",
        "美番",
        "日番剧",
        "动漫合集",
        "连续剧",
        "欧美剧",
        "美剧",
        "韩剧",
        "日剧",
        "港剧",
        "台剧",
        "泰剧",
        "陆剧",
        "华语剧",
        "华剧",
        "TV",
        "TVS",
        "TVSHOWS",
        "TV-SHOWS",
        "SERIES",
        "ANIME",
        "DRAMA",
    }
)


class VideoRenamer:
    """Extracts metadata from video files and generates organized paths."""

    # ==================== 进程级共享缓存（类属性） ====================
    # 同一进程内可能同时存在多个 VideoRenamer 实例（监控 handler / Web 手动验证 /
    # 网盘整理 / emya 入库）。若缓存是实例级，每个实例都会各自请求 TMDB/LLM；
    # 典型反例：/api/manual/validate 每次请求都 new 一个实例，同一目录多集并发
    # 验证时缓存完全不共享，single-flight 也失效，每集都会重复调用 LLM。
    # 因此全部缓存提升为类属性（进程内共享），配合线程安全 LRU 容器与
    # single-flight 合并（get_or_create / _llm_inflight），保证同 key 只发一次请求。
    _tmdb_cache: ThreadSafeLRUCache = ThreadSafeLRUCache(maxsize=2000)
    # 缓存键到 tmdb_id 的映射（用于同一剧集不同集数的快速查找）
    _tmdb_name_to_id: ThreadSafeLRUCache = ThreadSafeLRUCache(maxsize=5000)
    # TMDB 搜索结果缓存：避免重复搜索
    _search_cache: ThreadSafeLRUCache = ThreadSafeLRUCache(maxsize=2000)
    # 季后验年份匹配缓存：避免同一剧集重复请求
    _season_year_boost_cache: ThreadSafeLRUCache = ThreadSafeLRUCache(maxsize=2000)
    # 剧集集数容量缓存：tmdb_id -> (总集数, {季号: 该季集数})；详情缺失/请求失败
    # 不入缓存（下次重试）。用于「同名电视剧 vs 动漫」按文件集号剔除容量不足的
    # 候选（见 _filter_candidates_by_episode_capacity）
    _tv_episode_capacity_cache: ThreadSafeLRUCache = ThreadSafeLRUCache(maxsize=2000)
    # 条目别名/译名缓存：(media_type, tmdb_id) -> {归一化标题别名}
    # 用于按年份 + 别名消歧（如 2026 剧版《隐瞒之事》在 en-US 下名为
    # True Love in Disguise，但 JP 别名是 Kakushigoto）
    _alias_titles_cache: ThreadSafeLRUCache = ThreadSafeLRUCache(maxsize=2000)
    # 模糊类型判定缓存：避免批量处理时重复请求
    _type_resolve_cache: ThreadSafeLRUCache = ThreadSafeLRUCache(maxsize=2000)
    # LLM 文件名解析缓存：同一目录的多集（如 "剧名（2026）/01.mp4"、"02.mp4"）
    # 解析出的剧名相同，按「父目录 + 原始剧名」缓存，避免每集重复调用 LLM
    _llm_parse_cache: ThreadSafeLRUCache = ThreadSafeLRUCache(maxsize=2000)
    # 在途的 LLM 解析请求（single-flight）：同 key 的并发请求复用首个结果
    _llm_inflight: Dict[tuple, threading.Event] = {}
    _llm_cache_lock = threading.Lock()
    # 搜索空结果的写入时间戳（配合 _SEARCH_EMPTY_TTL 做短时负缓存）
    _search_empty_ttl: Dict[tuple, float] = {}
    # 按年份反推季号的缓存：(tmdb_id, year) -> 季号或 None（None 也缓存防重复查详情）
    _season_infer_cache: ThreadSafeLRUCache = ThreadSafeLRUCache(maxsize=2000)
    # ============ LLM 规则学习（AI 教程序识别） ============
    # 某父目录下无法提取集号的文件名样本池（父目录 -> 文件名列表），
    # 累积到阈值后调一次 LLM 总结命名规律并固化成 pattern，后续同类文件直接命中
    _episode_fail_pool: Dict[str, List[str]] = {}
    _episode_fail_lock = threading.Lock()
    # 学习中标记（防同目录并发重复触发）
    _episode_learning: Dict[str, bool] = {}
    # 学习失败防重（同一父目录学过一次失败就不再学，避免每文件重复调 LLM）
    _episode_failed_learning: set = set()
    # 已学到的集号提取规则（父目录 -> compiled re）
    _learned_episode_rules: ThreadSafeLRUCache = ThreadSafeLRUCache(maxsize=500)

    # 默认命名规则模板
    DEFAULT_NAMING_RULES = {
        "tv_show": "{show_name}{year_suffix}{tmdbid_suffix}/Season {season:02d}/{show_name} {season_episode}{quality_tags_suffix}{release_group_suffix}",
        "movie": "{movie_name}{year_suffix}{tmdbid_suffix}/{movie_name}{en_title_suffix}{year_suffix}{quality_tags_suffix}{release_group_suffix}",
        "anime": "{anime_name}/{season_name}/{anime_name} - S{season:02d}E{episode:02d}{quality_tags_suffix}{release_group_suffix}",
        "simple": "{title}{quality_tags_suffix}{release_group_suffix}",
    }

    # 默认字幕组与内容类型映射
    # content_type: anime=动漫, drama=电视剧, movie=电影
    DEFAULT_RELEASE_GROUP_MAPPING = {
        # ====== 国漫字幕组（明确映射到 drama）======
        # 这些字幕组主要做国产动漫/电视剧，优先使用 drama 以便通过 TMDB 信息判断子分类
        "VARYG": "anime",
        "Mortal": "anime",
        "Linn": "anime",
        "锅巴": "anime",
        "未定": "anime",
        "动漫花园": "anime",
        "GM-Team": "anime",
        "GM Team": "anime",
        # ====== 动漫字幕组 ======
        "VCB-Studio": "anime",
        "vcb-studio": "anime",
        "Vcbstudio": "anime",
        "Nekomoe kissaten": "anime",
        "Nekomoe": "anime",
        "喵萌奶茶屋": "anime",
        "喵萌": "anime",
        "动漫国字幕组": "anime",
        "动漫国": "anime",
        "Lilith-Raws": "anime",
        "Lilith": "anime",
        "LowPower-Raws": "anime",
        "LowPower": "anime",
        "EMR": "anime",
        "Moozzi2": "anime",
        "Reinforce": "anime",
        "Airota": "anime",
        "Kona": "anime",
        "Yousei-raws": "anime",
        "Yousei": "anime",
        "ANK-Raws": "anime",
        "ANK": "anime",
        "Sakurato": "anime",
        "Fumi-Raws": "anime",
        "Fumi": "anime",
        "Mingy": "anime",
        "MING": "anime",
        "ANi": "anime",
        "ANi-Raws": "anime",
        "Pas de Pop": "anime",
        "Pop": "anime",
        "SubsPlease": "anime",
        "Erai-raws": "anime",
        "HorribleRips": "anime",
        "Crackle": "anime",
        "Kodomount": "anime",
        "Mizuki": "anime",
        "Asakura": "anime",
        "NAG": "anime",
        "J播种": "anime",
        "DMG": "anime",
        "CASO": "anime",
        "SumiSora": "anime",
        "Sumi": "anime",
        "FLsnow": "anime",
        "FL": "anime",
        "XKsub": "anime",
        "XK": "anime",
        "Zeyao": "anime",
        "NC-Raws": "anime",
        "NC": "anime",
        "百冬练习生": "anime",
        "MISO": "anime",
        "Bean": "anime",
        "BeanSub": "anime",
        "FZSD": "anime",
        "SweetSub": "anime",
        "Sweet": "anime",
        "A-F": "anime",
        "SDMN": "anime",
        "UHA-Wings": "anime",
        "Wings": "anime",
        "NPU": "anime",
        "KTXP": "anime",
        "MCE翻译组": "anime",
        "极光字幕": "anime",
        "动音漫影": "anime",
        "星辰国漫": "anime",
        "幻樱字幕": "anime",
        "华盟字幕": "anime",
        "雪飘": "anime",
        "澄空学园": "anime",
        "天月": "anime",
        "悠哈璃羽": "anime",
        "璃羽": "anime",
        "LoliHouse": "anime",
        "Loli": "anime",
        "Sakura": "anime",
        "诸神字幕": "anime",
        "诸神": "anime",
        "Kamigami": "anime",
        "千羽": "anime",
        "梦蓝": "anime",
        "风之圣殿": "anime",
        "Haolin": "anime",
        "好林": "anime",
        "枫林社": "anime",
        "喵森": "anime",
        "Moe": "anime",
        "Moe-Raws": "anime",
        "爱咕噜": "anime",
        "爱咕噜字幕": "anime",
        "迪迪": "anime",
        "迪迪字幕": "anime",
        "Luminous": "anime",
        "Luminous字幕": "anime",
        "Kaleido": "anime",
        "Kaleido字幕": "anime",
        "Octopus": "anime",
        "Octopus字幕": "anime",
        "橘花": "anime",
        "橘花字幕": "anime",
        "星梦": "anime",
        "星梦字幕": "anime",
        "白羽": "anime",
        "白羽字幕": "anime",
        "天道": "anime",
        "天道字幕": "anime",
        "轻之国度": "anime",
        "轻国": "anime",
        "异域": "anime",
        "异域字幕": "anime",
        "小p优优": "anime",
        "小p": "anime",
        "吹雪": "anime",
        "吹雪字幕": "anime",
        "丸子": "anime",
        "丸子字幕": "anime",
        "小程序": "anime",
        "小程序字幕": "anime",
        "初音": "anime",
        "初音字幕": "anime",
        "晓星": "anime",
        "晓星字幕": "anime",
        "千夏": "anime",
        "千夏字幕": "anime",
        "萌月": "anime",
        "萌月字幕": "anime",
        "肉粽": "anime",
        "肉粽字幕": "anime",
        "星空": "anime",
        "星空字幕": "anime",
        "乐园": "anime",
        "乐园字幕": "anime",
        "动漫花园": "anime",
        "腾讯动漫": "anime",
        "SAGI": "anime",
        "Raku": "anime",
        "Zero-Raws": "anime",
        "Dazuraw": "anime",
        "KODAW": "anime",
        "沦波": "anime",
        "八王子": "anime",
        "Leopard-Raws": "anime",
        "IrizaRaws": "anime",
        "Kiss-Sub": "anime",
        "M-T": "anime",
        "WOLF": "anime",
        "WMSUB": "anime",
        "Studio GreenTea": "anime",
        "GreenTea": "anime",
        "orion origin": "anime",
        "Orion Origin": "anime",
        "FLsnow": "anime",
        "FLSNOW": "anime",
        "MagicStar": "drama",
        "AI-Raws": "anime",
        "AIRaws": "anime",
        "雪飘工作室": "anime",
        "雪飘": "anime",
        "Zero动漫": "anime",
        "GHOST": "anime",
        "Doomdos": "anime",
        "动漫花园": "anime",
        "腾讯动漫": "anime",
        # ====== 电视剧/综艺字幕组 ======
        "神舌字幕组": "drama",
        "神舌": "drama",
        "人人影视": "drama",
        "人人": "drama",
        "FIX字幕侠": "drama",
        "FIX": "drama",
        "追新番": "drama",
        "迅影网": "drama",
        "Sub Haddad": "drama",
        "土耳其语字幕": "drama",
        "凤凰天使": "drama",
        "凤凰天使字幕组": "drama",
        "韩迷字幕组": "drama",
        "韩迷": "drama",
        "幻想乐园": "drama",
        "悠乐": "drama",
        "橘子海外剧": "drama",
        "Dream字幕组": "drama",
        "Dream": "drama",
        "擦枪字幕": "drama",
        "擦枪": "drama",
        "射手字幕": "drama",
        "射手": "drama",
        "翻托邦字幕组": "drama",
        "翻托邦": "drama",
        "远鉴字幕组": "drama",
        "远鉴": "drama",
        "小玩剧字幕组": "drama",
        "小玩剧": "drama",
        "圣城字幕组": "drama",
        "圣城": "drama",
        "TDMSub": "drama",
        "百事特字幕": "drama",
        "百事特": "drama",
        "百科园字幕组": "drama",
        "YYeTs字幕组": "drama",
        "韩剧tv": "drama",
        "欧乐": "drama",
        "看韩剧": "drama",
        "韩剧热线": "drama",
        "韩流": "drama",
        "韩家园": "drama",
        "字幕港": "drama",
        "日菁字幕": "drama",
        "日菁": "drama",
        "东京字幕": "drama",
        "猪猪字幕": "drama",
        "弯弯字幕": "drama",
        "弯弯": "drama",
        "台剧字幕": "drama",
        "TVB": "drama",
        "粤语字幕": "drama",
        "飞屋字幕": "drama",
        "飞屋": "drama",
        "满汉全席": "drama",
        "破晓字幕": "drama",
        "破晓": "drama",
        "YYT": "drama",
        "听字幕": "drama",
        "R3字幕": "drama",
        "KRL字幕": "drama",
    }

    def __init__(
        self,
        tmdb_api_key: str,
        ai_service_url: Optional[str] = None,
        watch_path: Optional[Path] = None,
        naming_rules: Optional[Dict] = None,
        config: Optional[Dict] = None,
    ):
        tmdb_config = (config or {}).get("tmdb", {}) if config else {}
        self.tmdb_client = (
            TMDBClient(
                tmdb_api_key,
                base_url=tmdb_config.get("base_url"),
                rate_limit_per_sec=tmdb_config.get("rate_limit_per_sec"),
            )
            if tmdb_api_key
            else None
        )
        self.max_search_pages = int(
            tmdb_config.get("max_search_pages", 5) if tmdb_config else 5
        )
        self.ai_service_url = ai_service_url
        self.watch_path = watch_path
        self.naming_rules = naming_rules or self.DEFAULT_NAMING_RULES
        self.config = config  # 保存完整配置对象

        # 加载字幕组映射配置
        self._release_group_mapping = dict(DEFAULT_RELEASE_GROUP_MAPPING)
        custom_mapping = {}
        if config and isinstance(config, dict):
            custom_mapping = config.get("release_group_mapping", {})
            if custom_mapping:
                self._release_group_mapping.update(custom_mapping)
        if custom_mapping:
            logger.info(f"加载了 {len(custom_mapping)} 个自定义字幕组映射")

        # LLM 兜底识别初始化（优先从 DB 读取，兜底从 INI 配置读取）
        self.llm_translator = None
        self._llm_semaphore = threading.Semaphore(2)
        self._llm_fallback_enabled = False
        # 等待并发同类 LLM 请求的最长时间（秒），同时用作信号量排队超时
        self._llm_wait_timeout = 60
        llm_fallback_config = (
            config.get("llm_fallback", {})
            if config and isinstance(config, dict)
            else {}
        )
        try:
            self._llm_wait_timeout = int(
                llm_fallback_config.get("llm_wait_timeout", 60) or 60
            )
        except (TypeError, ValueError):
            self._llm_wait_timeout = 60
        if _config_bool(llm_fallback_config.get("enabled", False)):
            # 收集所有启用的 Provider
            providers = []

            # 优先从 DB 读取（懒导入避免循环依赖）
            try:
                from src.video_organizer.database.config_operations import (
                    get_llm_providers,
                )

                providers = get_llm_providers()
            except Exception:
                providers = []

            # DB 无数据时，从 INI 配置中读取（兼容旧版）
            if not providers and config and isinstance(config, dict):
                for i in range(1, 10):
                    provider_config = config.get(f"llm_provider_{i}", {})
                    # ConfigParser 的布尔值全是字符串（"False" 也是 truthy），
                    # 必须显式解析，否则 enabled=False 的 Provider 被当启用
                    if _config_bool(provider_config.get("enabled", False)):
                        providers.append(
                            {
                                "name": provider_config.get("name", f"provider_{i}"),
                                "api_url": provider_config.get("api_url", ""),
                                "api_key": provider_config.get("api_key", ""),
                                "model": provider_config.get("model", ""),
                                "enabled": True,
                                "weight": provider_config.get("weight", 1),
                                "timeout": provider_config.get("timeout", 30),
                                "max_retries": provider_config.get("max_retries", 2),
                                "max_tokens": provider_config.get("max_tokens", 4096),
                                "max_tokens_cap": provider_config.get(
                                    "max_tokens_cap", 16384
                                ),
                            }
                        )

            if providers:
                # 初始化 LLMTranslator（仅在有可用 Provider 时）
                self.llm_translator = LLMTranslator(providers=providers)
                if self.llm_translator.enabled:
                    self._llm_fallback_enabled = True
                    try:
                        max_concurrent = int(
                            llm_fallback_config.get("max_concurrent", 2)
                        )
                    except (TypeError, ValueError):
                        max_concurrent = 2
                    if max_concurrent > 0:
                        self._llm_semaphore = threading.Semaphore(max_concurrent)
                    logger.info(
                        f"VideoRenamer: LLM 兜底识别已启用 "
                        f"(providers={len(self.llm_translator.providers)}, "
                        f"strategy={self.llm_translator.strategy.value})"
                    )
            else:
                logger.warning("VideoRenamer: llm_fallback 已启用但没有可用的 Provider")

        # 解析器后端：native（默认，GuessIt 已移除）
        self._parser_backend = "native"
        if config and isinstance(config, dict):
            parser_config = config.get("parser", {})
            backend = parser_config.get("backend", "native")
            if backend in ("guessit", "hybrid"):
                logger.warning(
                    f"parser.backend='{backend}' 已废弃（GuessIt 已移除），使用 native"
                )
                backend = "native"
            self._parser_backend = backend

        # 确定性文件名解析器（分层规则引擎）
        self._native_parser = FilenameParser()

        # TMDB 缓存：避免同一剧集的每一集都重复请求 TMDB
        # 缓存键: show_name (或 tmdb_id)，值: 完整的元数据
        # 全部使用带容量上限的线程安全 LRU 容器：
        # - 防长跑内存膨胀（超限自动淘汰最久未使用条目）
        # - 多 worker 并发处理文件时读写原子，消除 check-then-act 竞态
        # 注：缓存本体是类属性（进程级共享），见类体定义；
        # 这里不再为每个实例单独创建，否则 /api/manual/validate 这类
        # 每请求 new 实例的路径会各自请求 TMDB/LLM
        logger.info("VideoRenamer: TMDB 缓存已初始化（进程级共享）")

        # 手动规则引擎初始化
        self.rule_engine = None
        self._locked_fields: Set[str] = set()
        if config and isinstance(config, dict):
            manual_rules_config = config.get("manual_rules", {})
            if manual_rules_config.get("enabled", False):
                rules_list = manual_rules_config.get("rules", [])
                # 优先从 DB 读取（UI 管理的规则），DB 无数据时回退 INI（与 LLM Provider 同模式）
                # 直接查 session/models，不经 config_operations（其 import 链含 web 层，
                # 在 CLI/监控进程里会触发循环导入）
                # manual_rules.use_db = False 可显式关闭 DB 读取（如单测传入自定义规则时，
                # 避免被本机 DB 中的规则覆盖）
                if manual_rules_config.get("use_db", True):
                    try:
                        from ...database.models import ManualRule
                        from ...database.session import get_session_local

                        with get_session_local()() as _db:
                            _rows = (
                                _db.query(ManualRule)
                                .filter(ManualRule.enabled == True)  # noqa: E712
                                .order_by(ManualRule.sort_order)
                                .all()
                            )
                            db_rules = [
                                {"rule": r.rule_text, "enabled": r.enabled}
                                for r in _rows
                            ]
                        if db_rules:
                            rules_list = db_rules
                    except Exception as e:
                        logger.debug(f"从 DB 读取手动规则失败，回退 INI: {e}")
                normalize_symbols = manual_rules_config.get("normalize_symbols", True)
                self.rule_engine = ManualRuleEngine(
                    rules_config=rules_list,
                    enabled=True,
                    normalize_symbols=normalize_symbols,
                )
                if self.rule_engine and self.rule_engine.rules:
                    logger.info(
                        f"VideoRenamer: 手动规则引擎已启用，加载 {len(self.rule_engine.rules)} 条规则"
                    )
                else:
                    logger.info("VideoRenamer: 手动规则引擎已启用但无有效规则")
            else:
                logger.info("VideoRenamer: 手动规则引擎已禁用")

        # media_type 置信度解析器初始化
        self._media_type_resolver = MediaTypeResolver(
            release_group_mapping=self._release_group_mapping
        )
        logger.info("VideoRenamer: MediaTypeResolver 已初始化")

    def _merge_metadata(
        self,
        target: Dict,
        source: Optional[Dict],
        locked_fields: Set[str],
        validate_type: bool = True,
    ) -> Dict:
        """
        合并元数据，增加类型一致性校验

        Args:
            target: 目标元数据
            source: 源元数据
            locked_fields: 锁定字段集合
            validate_type: 是否验证 media_type 一致性（默认 True）

        Returns:
            合并后的元数据
        """
        if source is None:
            source = {}

        # 类型一致性校验：防止跨类型污染
        if validate_type:
            target_type = target.get("media_type")
            source_type = source.get("media_type")

            if target_type and source_type and target_type != source_type:
                logger.warning(
                    f"元数据类型不一致：target={target_type}, source={source_type}，"
                    f"保留 target 类型，仅合并安全字段"
                )
                # 只合并与类型无关的安全字段（质量标签、发布组等）
                safe_fields = [
                    "quality_tags",
                    "release_group",
                    "screen_size",
                    "video_codec",
                    "audio_codec",
                    "source",
                    "container",
                ]
                for key in safe_fields:
                    if key in source and key not in locked_fields:
                        target[key] = source[key]
                return target

        # 正常合并：跳过已锁定的字段
        for key, value in source.items():
            if key not in locked_fields:
                target[key] = value
        return target

    def _apply_locked_fields_preserve(
        self, metadata: Dict, locked_fields: Set[str]
    ) -> None:
        """确保锁定字段的值不丢失（用于某些步骤后恢复）"""
        # 现在不需要单独恢复，因为所有合并都走 _merge_metadata
        pass

    def extract_metadata(
        self, file_path: Union[str, Path], media_type_hint: Optional[str] = None
    ) -> Dict:
        """
        从视频文件路径中提取元数据，支持父目录信息补全。

        Args:
            file_path (Union[str, Path]): 文件路径
            media_type_hint (str, optional): 媒体类型提示（tv, movie等）

        Returns:
            Dict: 提取的元数据
        """
        try:
            if isinstance(file_path, str):
                file_path = Path(file_path)

            if not hasattr(file_path, "name"):
                logger.error(f"无效的file_path参数: {file_path}")
                return {}

            # 解码文件名（处理 URL 编码的中文文件名）
            decoded_filename = decode_filename(file_path.name)
            if decoded_filename != file_path.name:
                logger.debug(f"解码文件名: {file_path.name} -> {decoded_filename}")

            # ⚙ 后缀不是「点 + 字母数字」的条目不是视频文件：139 秒传/网盘清单
            # 里的 0 字节说明文本或目录名（如 “1.本片可做为设备测试片使用”、
            # “2.非自动匹配切换帧速率为59.94或者60”）——注意
            # ``Path('1.本片可…').suffix`` 会返回整个中文串，看起来“有后缀”。
            # 这类条目会被 L2「中文剧名目录 + 数字开头」当成集号，误配成父目录
            # 电影的第 1/2 集，因此直接跳过识别。
            if not re.fullmatch(r"\.[A-Za-z0-9]{1,8}", file_path.suffix):
                logger.warning(f"无有效扩展名，按非视频文件跳过识别: {file_path.name}")
                return {}

            # 0. 应用手动规则（如果启用）
            locked_fields: Set[str] = set()
            processed_filename: str = decoded_filename
            if self.rule_engine and self.rule_engine.enabled:
                try:
                    # 初始化基础元数据，包含待处理文件名
                    base_metadata = {"_processed_filename": decoded_filename}
                    initial_metadata = self.rule_engine.apply_rules(
                        base_metadata, file_path
                    )
                    locked_fields = self.rule_engine.get_locked_fields()
                    logger.debug(f"手动规则已应用，锁定字段: {locked_fields}")
                    # 提取处理后的文件名用于后续解析
                    processed_filename = initial_metadata.pop(
                        "_processed_filename", decoded_filename
                    )
                    metadata = initial_metadata
                except Exception as e:
                    logger.warning(f"手动规则应用失败，继续常规流程: {e}")
                    locked_fields = set()
                    metadata = {}
            else:
                metadata = {}

            # 预提取并剥离 tmdbid 标记，防止其数字被误识别为集号/季号/发布组
            # 支持两种格式：
            # 1. 简单格式: {tmdbid=123} 或 [tmdbid=123]
            # 2. 完整格式: {[tmdbid=123;type=tv]} 或 {[tmdbid=123;type=movie]}

            # 先尝试完整格式（手动规则 DSL 格式）
            full_marker_match = re.search(
                r"\{\[(?:tmdbid|doubanid)=(\d+);type=(tv|movie)(?:;s=\d+)?(?:;e=\d+)?\]\}",
                processed_filename,
                re.IGNORECASE,
            )
            if full_marker_match:
                extracted_tmdb_id = full_marker_match.group(1)
                extracted_media_type = full_marker_match.group(2).lower()

                if "tmdb_id" not in locked_fields and not metadata.get("tmdb_id"):
                    metadata["tmdb_id"] = extracted_tmdb_id
                    locked_fields.add("tmdb_id")
                    logger.debug(f"从文件名提取 tmdb_id: {extracted_tmdb_id}")

                if "media_type" not in locked_fields and not metadata.get("media_type"):
                    metadata["media_type"] = extracted_media_type
                    locked_fields.add("media_type")
                    logger.debug(f"从文件名提取 media_type: {extracted_media_type}")

                # 从解析用文件名中剥离完整标记
                processed_filename = re.sub(
                    r"\{\[(?:tmdbid|doubanid)=\d+;type=(?:tv|movie)(?:;s=\d+)?(?:;e=\d+)?\]\}",
                    "",
                    processed_filename,
                    flags=re.IGNORECASE,
                ).strip()
                logger.debug(f"剥离完整 DSL 标记后文件名: '{processed_filename}'")
            else:
                # 尝试简单格式（支持 {tmdbid=123}/{tmdbid-123}/{tmdb-123}，
                # tmdb- 无 id 形态是 README 文档化的 tmdbid_suffix 约定）
                simple_marker_match = re.search(
                    r"[\[\{]tmdb(?:id)?[=-](\d+)[\]\}]", processed_filename
                )
                if simple_marker_match:
                    extracted_tmdb_id = simple_marker_match.group(1)
                    if "tmdb_id" not in locked_fields and not metadata.get("tmdb_id"):
                        metadata["tmdb_id"] = extracted_tmdb_id
                        logger.debug(
                            f"从文件名提取 tmdb_id (简单格式): {extracted_tmdb_id}"
                        )
                    # 从解析用文件名中剥离简单标记
                    processed_filename = re.sub(
                        r"[\[\{]tmdb(?:id)?[=-]\d+[\]\}]", "", processed_filename
                    ).strip()
                    logger.debug(
                        f"剥离简单 tmdbid 标记后文件名: '{processed_filename}'"
                    )

            # 在整个路径字符串中搜索 tmdbid 标记（兜底：文件名和父目录中任意层级都生效）
            if "tmdb_id" not in locked_fields and not metadata.get("tmdb_id"):
                path_str = str(file_path)
                full_marker_match_path = re.search(
                    r"\{\[(?:tmdbid|doubanid)=(\d+);type=(tv|movie)(?:;s=\d+)?(?:;e=\d+)?\]\}",
                    path_str,
                    re.IGNORECASE,
                )
                if full_marker_match_path:
                    metadata["tmdb_id"] = full_marker_match_path.group(1)
                    locked_fields.add("tmdb_id")
                    logger.info(f"从完整路径提取到 tmdb_id: {metadata['tmdb_id']}")
                    if "media_type" not in locked_fields and not metadata.get(
                        "media_type"
                    ):
                        metadata["media_type"] = full_marker_match_path.group(2).lower()
                        locked_fields.add("media_type")
                else:
                    simple_marker_match_path = re.search(
                        r"[\[\{]tmdb(?:id)?[=-](\d+)[\]\}]", path_str
                    )
                    if simple_marker_match_path:
                        metadata["tmdb_id"] = simple_marker_match_path.group(1)
                        locked_fields.add("tmdb_id")
                        logger.info(
                            f"从完整路径提取到 tmdb_id (简单格式): {metadata['tmdb_id']}"
                        )

            # 清理剥离后的残留分隔符（如 ".." 等）
            processed_filename = re.sub(r"\.{2,}", ".", processed_filename).strip(". ")
            processed_filename = re.sub(r"_{2,}", "_", processed_filename).strip("_ ")

            # 预先从文件名提取发布组（独立于 _extract_with_regex，避免因函数异常而丢失）
            release_group_from_filename = ""
            rg_match = re.match(r"^\[([^\]]+)\]", processed_filename)
            if rg_match:
                potential_group = rg_match.group(1)
                is_chinese_only = bool(re.match(r"^[\u4e00-\u9fff]+$", potential_group))
                # 正则还没运行，metadata.get("show_name") 可能为空，所以额外判断：
                # 纯中文且长度 >= 2 的更可能是剧名而非发布组
                if not (is_chinese_only and len(potential_group) >= 2):
                    release_group_from_filename = potential_group
            logger.debug(f"预提取发布组: '{release_group_from_filename}'")

            # 1. 首先尝试从文件名提取（使用可能被规则修改过的文件名）
            regex_meta = self._extract_with_regex(processed_filename) or {}
            logger.debug(
                f"regex_meta keys={list(regex_meta.keys()) if regex_meta else None}, release_group={regex_meta.get('release_group') if regex_meta else None}"
            )
            metadata = self._merge_metadata(metadata, regex_meta, locked_fields)
            logger.debug(
                f"after merge, metadata release_group='{metadata.get('release_group')}', show_name='{metadata.get('show_name')}'"
            )

            # 清洗 show_name：去除被正则错误捕获的季集信息（如 "Wednesday S01E01"）
            show_name = metadata.get("show_name", "")
            if show_name:
                cleaned_show_name = re.sub(
                    r"\s*S\d+E\d+\s*$", "", show_name, flags=re.IGNORECASE
                ).strip()
                if cleaned_show_name != show_name:
                    logger.debug(
                        f"清洗 show_name: '{show_name}' -> '{cleaned_show_name}'"
                    )
                    metadata["show_name"] = cleaned_show_name

            # 1.4 确定性解析（分层规则引擎）
            try:
                native = self._native_parser.parse(str(file_path))
                if native:
                    for k, v in native.items():
                        if v is not None and k not in locked_fields:
                            metadata[k] = v
                    logger.info(f"原生确定性解析命中: {native}")
            except Exception as e:
                logger.warning(f"原生确定性解析失败: {e}")

            # 1.4.5 统一 original_filename 为完整路径：
            # regex 会把「处理后的纯文件名」塞进 original_filename（_extract_with_regex
            # 收到的是 decoded_filename），若不纠正，未命中 native 的文件在 LLM 兜底
            # （_enrich_with_tmdb 备选策略3）时只能看到文件名、丢失父目录线索；
            # 且 _build_llm_parse_cache_key 按父目录分组，完整路径才能让同目录多集共享缓存
            if "original_filename" not in locked_fields:
                metadata["original_filename"] = str(file_path)

            # 确保预提取的发布组不被后续解析覆盖（预提取 = 文件名前缀[XX]，优先级最高）
            if release_group_from_filename:
                metadata["release_group"] = release_group_from_filename
                logger.debug(f"使用文件名预提取发布组: {release_group_from_filename}")

            # 2. 判断是否需要从父目录补全信息
            fragment_keywords = [
                "OP",
                "ED",
                "NCOP",
                "NCED",
                "PV",
                "Trailer",
                "SP",
                "Special",
                "OVA",
                "ONA",
                "NC",
                "EXTRAS",
                # 分类目录词（"影视资源/电影/G/..." 的电影 / 动漫 / 电视剧等
                # 是顶层分类，不是剧名）
                "电影",
                "MOVIE",
                "FILM",
                "动漫",
                "动画",
                "ANIME",
                "电视剧",
                "剧集",
                "TV",
                "综艺",
                "纪录片",
                "DOCUMENTARY",
                "演唱会",
                "音乐",
                # 分类目录词补全：ACG 语境下的番剧分类目录
                "番剧",
                "新番",
            ]
            extracted_show_name = metadata.get("show_name") or ""

            is_fragment = extracted_show_name.upper() in fragment_keywords
            # 如果剧名全是数字（有些正则误抓），也视为无效
            is_invalid_name = extracted_show_name.isdigit()
            # 如果剧名只包含季集信息（如 S01E81 / 第11集 / EP04），也视为无效
            is_season_episode_only = bool(
                re.match(r"^S\d+E\d+", extracted_show_name.upper())
                or re.match(r"^第\d+[集话話期]", extracted_show_name)
                or re.match(r"^EP?\d+", extracted_show_name.upper())
            )

            # 只有集号、无显式季标记（EPxx/裸集号/第N集）也要查父目录补季号：
            # 如 "使徒行者2.EP28.mkv" 在 "Season 02" 目录下 → season=2；
            # 文件名带 S03E01/第2季/Season 1 则尊重文件名，不查
            _only_episode_no_explicit_season = bool(
                metadata.get("episode")
                and not re.search(
                    r"(?i)(?:^|[\s\-_.(（])s\d{1,2}(?:e\d+)?(?:$|[\s\-_.)）])|第\d+季|season\s*\d+",
                    file_path.name,
                )
            )

            should_lookup_parent = (
                not metadata.get("show_name")
                or is_fragment
                or is_invalid_name
                or is_season_episode_only
                or _only_episode_no_explicit_season
            )

            if should_lookup_parent:
                try:
                    # 向上查找最多三级父目录（支持 剧名(年份)/全季合集/1-100 4K/文件 等多级结构）
                    parent_dirs = []
                    current = file_path.parent
                    search_limit = 3
                    for _ in range(search_limit):
                        if (
                            current
                            and current.name
                            and not (current.name.endswith(":") or current.name == "/")
                        ):
                            parent_dirs.append(current)
                            current = current.parent
                        else:
                            break

                    for p_dir in parent_dirs:
                        # 解码父目录名
                        decoded_parent_name = decode_filename(p_dir.name)
                        parent_metadata = self._extract_with_regex(decoded_parent_name)
                        if not parent_metadata:
                            continue

                        # S01 / Season 02 / 第2季 目录名直接提取季号（_extract_with_regex
                        # 对裸 ``S01`` 不识别 season），主流结构 剧名(2024)/S01/01.mp4
                        m_s = re.match(
                            r"^(?:S|Season\s*|第)(\d+)(?:[季话話]|E\d+)?$",
                            p_dir.name.strip(),
                            re.IGNORECASE,
                        )
                        # 文件自身无显式季标记（S01/第1季/Season 1）时，目录季号优先于
                        # EPxx/裸集号的默认 season=1（如 "使徒行者2.EP28.mkv" 在
                        # "Season 02" 目录下 → season=2）；文件名带 S03E01 则始终尊重
                        file_name_has_explicit_season = bool(
                            re.search(
                                r"(?i)(?:^|[\s\-_.(（])s\d{1,2}(?:e\d+)?(?:$|[\s\-_.)）])|第\d+季|season\s*\d+",
                                file_path.name,
                            )
                        )
                        if (
                            m_s
                            and (
                                not metadata.get("season")
                                or not file_name_has_explicit_season
                            )
                            and "season" not in locked_fields
                        ):
                            metadata["season"] = str(int(m_s.group(1)))
                            logger.debug(
                                f"从父目录 '{p_dir.name}' 中补全了季号: {metadata['season']}"
                            )

                        # 季号补全独立于剧名：即使 show_name 是伪剧名
                        # （如 ``Season 01`` 提取出 ``Season``），季号本身仍有效
                        if (
                            parent_metadata.get("season")
                            and (
                                not metadata.get("season")
                                or not file_name_has_explicit_season
                            )
                            and "season" not in locked_fields
                        ):
                            metadata["season"] = parent_metadata["season"]
                            logger.debug(
                                f"从父目录 '{p_dir.name}' 中补全了季号: {metadata['season']}"
                            )

                        show_candidate = parent_metadata.get("show_name")
                        if show_candidate:
                            # 再次清洗以去除 BDrip, S02 等干扰
                            show_candidate = self._clean_filename_for_search(
                                show_candidate
                            )
                        # ⚙ 目录名常见冗余尾词："胆大党系列" → "胆大党"。系列
                        # 目录（XX系列/XX合集）在 139 秒传里是资源站组织方式，
                        # TMDB 收录名通常不带"系列"，且搜"胆大党系列"命中率为 0
                        if (
                            show_candidate
                            and show_candidate.endswith("系列")
                            and len(show_candidate) > 2
                        ):
                            show_candidate = show_candidate[:-2].strip()
                        # 跳过不像剧名的中间层（``1-100 4K`` / ``第1-100话`` /
                        # ``合集 全1-100话 4K`` / ``Season 01`` 的 ``Season`` /
                        # 带修饰词的季节目录 ``第一季 蓝光原盘REMUX…`` /
                        # 分类目录 ``番剧`` / ``新番``），继续向上级查找真实剧名目录
                        if not show_candidate or self._is_garbage_show_candidate(
                            show_candidate
                        ):
                            continue

                        # 补全缺失字段（不覆盖已有值）
                        for key in ["show_name", "year", "season", "tmdb_id"]:
                            # 如果字段已锁定，跳过
                            if key in locked_fields:
                                continue
                            val = parent_metadata.get(key)
                            if key == "show_name":
                                val = show_candidate

                            # 如果是片段/季集模式/纯数字伪剧名，强制覆盖 show_name
                            # ⚙ 纯数字 show_name（`is_invalid_name`）必须一并覆盖：
                            # 文件名本身只有年份时（`八仙！/2026.2160p.60fps…iso`
                            # 的正则抽出的剧名是 `2026`），不覆盖会把年份当片名去搜，
                            # TMDB 返回一堆 "2026" 同名条目并误配成随机剧集
                            # （实测命中一个叫 2026 的 tv id=327781）
                            if (
                                is_fragment or is_season_episode_only or is_invalid_name
                            ) and key == "show_name":
                                metadata[key] = val
                            # 否则只在字段为空时补全
                            elif not metadata.get(key) and val:
                                metadata[key] = val

                        logger.info(
                            f"从父目录 '{p_dir.name}' 中补全了剧名: {metadata.get('show_name')}"
                        )
                        if metadata.get("show_name"):
                            break

                    if (
                        not metadata.get("show_name")
                        and "show_name" not in locked_fields
                        and len(file_path.parts) > 1
                    ):
                        # 最后的尝试：直接拿一级父目录名并清洗（仅当不是伪剧名）
                        raw_parent_name = file_path.parent.name
                        raw_candidate = self._clean_filename_for_search(raw_parent_name)
                        if not self._is_garbage_show_candidate(raw_candidate):
                            metadata["show_name"] = raw_candidate

                except Exception as e:
                    logger.error(f"父目录元数据提取失败: {e}")

            # 2.5 独立保留父目录名，作为 TMDB 搜索的降级备选
            # 文件名中的剧名可能与 TMDB 收录名不一致（如英文文件名+中文目录名），
            # 此时用父目录名重新搜索 TMDB 往往能命中，因此无条件保留父目录名
            if "parent_show_name" not in metadata:
                try:
                    for part_name in reversed(file_path.parts[:-1]):
                        # ⚙ Windows 盘符（``D:\\``）不是目录名：`Path` 的 parts
                        # 会把 ``D:/Downloads/...`` 拆出 ``'D:\\'`` 这一级（不是
                        # 单字符 ``'\\'``，旧过滤条件漏掉）。若盘符被当真父目录名，
                        # 识别失败时兜底策略会拿 ``D:\\`` 去 TMDB 搜——返回 100 条
                        # 随机热门条目按得分误配（实测 ``Downloads/Melina.2000...``
                        # 被随机配成“吸血鬼猎人D”9463）
                        if (
                            not part_name
                            or part_name in ("", "/", "\\", ":")
                            or re.fullmatch(r"[A-Za-z]:[\\/]?", part_name)
                        ):
                            continue
                        raw_name = part_name
                        if "(" in raw_name:
                            raw_name = raw_name.split("(")[0].strip()
                        decoded_name = decode_filename(raw_name)
                        parent_md = self._extract_with_regex(
                            decoded_name, keep_trailing_number=True
                        )
                        candidate = parent_md.get("show_name") if parent_md else None
                        if not candidate:
                            candidate = self._clean_filename_for_search(decoded_name)
                        # ⚙ 同 show_name 补全：剥离目录名冗余尾词 "系列"
                        if (
                            candidate
                            and candidate.endswith("系列")
                            and len(candidate) > 2
                        ):
                            candidate = candidate[:-2].strip()
                        if not candidate:
                            continue
                        upper_candidate = candidate.upper()
                        if (
                            upper_candidate in fragment_keywords
                            or self._is_garbage_show_candidate(candidate)
                        ):
                            continue
                        metadata["parent_show_name"] = candidate
                        logger.debug(f"保留父目录名 '{candidate}' 作为 TMDB 搜索备选")
                        break
                except Exception as e:
                    logger.debug(f"父目录名提取失败: {e}")

            # 2.9 统一清洗 show_name 技术残留：regex/native/父目录各来源都可能
            # 把帧率/编码/音轨/字幕描述带进标题（如 "上海正午2：上海骑士."
            # "Shanghai.Knights.2003.1080p.24fps.SDR.H.264.8bit.DD5.1.内封字幕"
            # 的 24fps/H 264/DD5 1/内封字幕），残留会污染 TMDB 搜索与输出路径名。
            # ⚙ 优先用结构性提取——点号分隔规范命名以 4 位年份为硬边界切标题
            # （确定性，不依赖标签词表）；不适用于年份边界时再逐词反剥残留
            if metadata.get("show_name") and "show_name" not in locked_fields:
                _structural = _extract_title_via_year_boundary(
                    str(metadata.get("original_filename") or "")
                )
                if _structural and _structural != metadata["show_name"]:
                    logger.info(
                        f"结构性标题提取（年份边界）: "
                        f"'{metadata['show_name']}' -> '{_structural}'"
                    )
                    metadata["show_name"] = _structural
                # 中文主名化："砍人快乐 Freaky" → "砍人快乐"（外文音译/翻译
                # 副标题剥离，片名主名应为纯中文；英文音译仅用于搜索时由
                # _prepare_search_term 剥离，输出名由 TMDB 题名覆盖）
                _cn_only = _strip_trailing_transliteration(metadata["show_name"])
                if _cn_only != metadata["show_name"]:
                    logger.info(
                        f"show_name 中文主名化: "
                        f"'{metadata['show_name']}' -> '{_cn_only}'"
                    )
                    metadata["show_name"] = _cn_only
                _sn = metadata["show_name"]
                _sn = _TECH_RESIDUE_RE.sub(" ", _sn)
                _sn = _SUBTITLE_TAG_RE.sub(" ", _sn)
                _sn = re.sub(r"\s+[\\[{]tmdb(?:id)?\s*[-=]?\s*[\\]}]\s*", " ", _sn)
                _sn = re.sub(r"\s{2,}", " ", _sn).strip().rstrip(".- _")
                if _sn and _sn != metadata["show_name"]:
                    logger.info(
                        f"清洗 show_name 技术残留: "
                        f"'{metadata['show_name']}' -> '{_sn}'"
                    )
                    metadata["show_name"] = _sn

            # 3. 补全媒体类型（如果未锁定）
            if media_type_hint and "media_type" not in locked_fields:
                metadata["media_type"] = media_type_hint
                # 将 media_type_hint 视为外部明确指定，应该锁定防止被覆盖
                locked_fields.add("media_type")
                logger.debug(f"使用 media_type_hint: {media_type_hint}，已锁定")

            # 3.5 使用 MediaTypeResolver 统一判断 media_type（置信度机制）
            if "media_type" not in locked_fields:
                # 收集各来源的 media_type 判断结果
                sources = {
                    "manual_rule": (
                        metadata.get("media_type") if locked_fields else None
                    ),
                    "regex": regex_meta.get("media_type") if regex_meta else None,
                    "guessit": None,
                    "locked": "media_type" in locked_fields,
                }

                # 使用 MediaTypeResolver 解析最终的 media_type 和置信度
                resolved_type, confidence = self._media_type_resolver.resolve(
                    metadata, sources
                )

                if resolved_type:
                    metadata["media_type"] = resolved_type
                    metadata["_media_type_confidence"] = (
                        confidence  # 保存置信度供后续使用
                    )
                    logger.info(
                        f"MediaTypeResolver 判定: media_type={resolved_type}, "
                        f"confidence={confidence:.2f}"
                    )
                else:
                    # 未知类型，使用默认逻辑：有 season 或 episode 就认为是 tv
                    has_season = (
                        metadata.get("season") is not None
                        and metadata.get("season") != ""
                    )
                    has_episode = (
                        metadata.get("episode") is not None
                        and metadata.get("episode") != ""
                    )
                    if has_season or has_episode:
                        metadata["media_type"] = "tv"
                        metadata["_media_type_confidence"] = 0.5
                        logger.info(
                            f"检测到季集信息 (season={metadata.get('season')}, "
                            f"episode={metadata.get('episode')})，默认识别为电视剧类型"
                        )
            else:
                # media_type 已被锁定
                metadata["_media_type_confidence"] = 1.0
                logger.debug("media_type 已被手动规则锁定")

            # 4. 如果仍没有 show_name，使用智能清洗
            if not metadata.get("show_name"):
                metadata["show_name"] = (
                    self._clean_filename_for_search(file_path.name) or file_path.stem
                )

            # # 5. AI 服务辅助
            # if (self.ai_service_url and
            #     (not metadata.get('show_name') or not metadata.get('season') or not metadata.get('episode'))):
            #     try:
            #         metadata = self._extract_with_ai(file_path.name, metadata)
            #     except Exception as e:
            #         logger.error(f"AI服务提取元数据失败: {e}")

            # 5.5 从父目录路径中提取年份（如 "将夜（2026）" → year=2026）
            # 文件名中的年份可能是季播出年份而非首播年份，所以搜索阶段不传年份，
            # 但这里提取出来供 _get_season_year_boost 在搜索结果中按年份匹配使用
            if not metadata.get("year") and "year" not in locked_fields:
                try:
                    for p_dir in file_path.parents:
                        if not p_dir.name or p_dir.name in [".", ""]:
                            continue
                        # 匹配中文/英文括号中的 4 位年份：将夜（2026）
                        year_match = re.search(r"[（\(](\d{4})[）\)]", p_dir.name)
                        if year_match:
                            candidate_year = int(year_match.group(1))
                            # 验证是合理的年份范围
                            if 1900 <= candidate_year <= 2030:
                                metadata["year"] = candidate_year
                                logger.debug(
                                    f"从父目录 '{p_dir.name}' 提取到年份: {candidate_year}"
                                )
                                break
                except Exception as e:
                    logger.debug(f"父目录年份提取失败: {e}")

            # 5.5 「分段短篇」标记（Part N）：只做两件事——
            # 1) 搜索时允许剥掉分段名/Part N 重试（_segment_part_search_candidates）
            # 2) 写入 metadata["part"]，供命名阶段把它拼回文件名后缀
            #    否则同一总条目的多段会生成同名文件（互相覆盖/冲突）
            if "part" not in locked_fields and not metadata.get("part"):
                _part_label = _extract_part_label(str(file_path))
                if _part_label:
                    metadata["part"] = _part_label
                    logger.info(
                        f"检测到分段标记 '{_part_label}'：搜索时可剥离，"
                        f"输出文件名保留该后缀"
                    )

            # 6. TMDB 丰富
            if metadata.get("show_name"):
                try:
                    # 保存锁定字段的快照（防止被后续修改覆盖）
                    locked_snapshot = {
                        k: metadata[k] for k in locked_fields if k in metadata
                    }
                    # 清洗 show_name（用于 TMDB 查询）
                    show_name = metadata["show_name"]
                    show_name = re.sub(r"^\[[^\]]+\]\s*", "", show_name)
                    show_name = re.sub(r"【([^】]+)】", r"\1", show_name)
                    for tag in [
                        "AHTV",
                        "CCTV",
                        "BTV",
                        "HunanTV",
                        "JSTV",
                        "ZJTV",
                        "GM-Team",
                        "Team",
                        "Group",
                        "Raws",
                        "Studio",
                    ]:
                        show_name = re.sub(
                            r"^\s*" + re.escape(tag) + r"\s*",
                            "",
                            show_name,
                            flags=re.IGNORECASE,
                        )
                    show_name = show_name.strip()
                    # 临时替换为清洗后的 show_name 供 TMDB 查询使用
                    metadata["show_name"] = show_name

                    if self.tmdb_client:
                        type_conf = metadata.get("_media_type_confidence", 0.0)
                        # 目录 IMDB ID 类型判定：已整理目录常带 {tt1727824} 标记，
                        # 直接用 IMDB ID 反查 TMDB 得到权威 media_type——
                        # 远比「multi 搜索+年份猜谜」可靠（《女巫》目录 {tt4263482}
                        # 直定位 2015 电影，不被 2004 同名剧季年份误判成 tv）。
                        # 仅当文件名无季集标记或类型未锁定时信任（有 SxxExx/第N集
                        # 等硬剧集标记时文件名信号优先）
                        if "media_type" not in locked_fields:
                            try:
                                _imdb_m = re.search(r"\{tt(\d+)\}", str(file_path))
                                _no_se_ep = not (
                                    metadata.get("season") and metadata.get("episode")
                                )
                                if _imdb_m and _no_se_ep:
                                    _found = self.tmdb_client.find_by_imdb_id(
                                        "tt" + _imdb_m.group(1)
                                    )
                                    if _found and _found.get("media_type"):
                                        metadata["media_type"] = _found["media_type"]
                                        metadata["_media_type_confidence"] = 1.0
                                        # 保留 find 的 tmdb_id：搜索链失败时回填，
                                        # 避免 "少年汉尼拔 - Unrated" 这类搜索词
                                        # 污染导致完全识别失败
                                        if _found.get("id"):
                                            metadata["_imdb_fallback_tmdb_id"] = _found[
                                                "id"
                                            ]
                                        locked_fields.add("media_type")
                                        logger.info(
                                            f"目录 IMDB ID {_imdb_m.group(1)} "
                                            f"类型判定: media_type="
                                            f"{_found['media_type']}"
                                        )
                            except Exception as _e:
                                logger.debug(f"目录 IMDB ID 类型判定失败: {_e}")
                        # 模糊类型判定：低置信度且无强季集信号时，
                        # 用 TMDB multi 搜索（不传年份）+ 年份本地筛选判定类型
                        if (
                            "media_type" not in locked_fields
                            and metadata.get("year")
                            and type_conf < 0.7
                            and not (metadata.get("season") and metadata.get("episode"))
                        ):
                            ambiguous_type = (
                                self._resolve_ambiguous_media_type_via_tmdb(
                                    metadata, metadata.get("year")
                                )
                            )
                            if ambiguous_type:
                                metadata["media_type"] = ambiguous_type
                                metadata["_media_type_confidence"] = 0.7
                                logger.info(
                                    f"模糊类型判定成功: media_type={ambiguous_type}, "
                                    f"confidence=0.7 (由 TMDB multi 搜索+年份筛选确定)"
                                )
                        logger.info(
                            f"[DEBUG]  before _enrich_with_tmdb: release_group='{metadata.get('release_group')}', show_name='{metadata.get('show_name')}'"
                        )
                        tmdb_meta = self._enrich_with_tmdb(dict(metadata))
                        # 确保 tmdb_meta 是字典
                        if tmdb_meta is None:
                            tmdb_meta = {}
                        # 以 TMDB 结果的 media_type 为准更新 metadata，避免 _merge_metadata 的类型一致性检查拦截
                        # 强 TV 信号保护：存在 season+episode 时拒绝被 movie 结果反向覆盖
                        if (
                            "media_type" in tmdb_meta
                            and "media_type" not in locked_fields
                        ):
                            strong_tv_signal = (
                                metadata.get("season") is not None
                                and metadata.get("episode") is not None
                            )
                            # 电影续集豁免：TMDB movie 结果年份与文件名年份匹配时，
                            # season/episode 疑为续集号（如 小精灵2 Gremlins 2 (1990)），
                            # 允许被 movie 结果覆盖
                            if strong_tv_signal and metadata.get("year"):
                                _tmdb_year = str(
                                    tmdb_meta.get("release_date")
                                    or tmdb_meta.get("first_air_date")
                                    or ""
                                )[:4]
                                if _tmdb_year == str(metadata["year"]):
                                    logger.warning(
                                        f"电影续集豁免：TMDB movie 年份 {_tmdb_year} 与文件名"
                                        f"年份匹配，season/episode 疑为续集号，允许覆盖为 movie"
                                    )
                                    strong_tv_signal = False
                            if (
                                strong_tv_signal
                                and tmdb_meta.get("media_type") == "movie"
                            ):
                                logger.warning(
                                    f"TMDB 结果 media_type=movie 但存在强 TV 信号 "
                                    f"(season={metadata.get('season')}, "
                                    f"episode={metadata.get('episode')})，"
                                    f"拒绝覆盖为 movie，保持原判定"
                                )
                            else:
                                metadata["media_type"] = tmdb_meta["media_type"]
                        # 合并未锁定的字段
                        metadata = self._merge_metadata(
                            metadata, tmdb_meta, locked_fields
                        )
                        # 恢复锁定字段为原始值（规则设置的值）
                        for k, v in locked_snapshot.items():
                            metadata[k] = v
                    else:
                        # 恢复锁定字段
                        for k, v in locked_snapshot.items():
                            metadata[k] = v
                        logger.warning("TMDB 客户端未初始化，跳过元数据丰富")
                except Exception as e:
                    logger.error(f"TMDB元数据丰富失败: {e}")

            # 7. 最终兜底填充
            if "show_name" not in locked_fields:
                metadata.setdefault("show_name", file_path.stem)
            # 始终保存完整路径用于LLM兜底，但如果 original_filename 被锁定则跳过
            logger.debug(f"设置original_filename: {file_path} (full path)")
            if "original_filename" not in locked_fields:
                metadata["original_filename"] = str(file_path)
            logger.debug(
                f"DEBUG: 7.兜底填充后 original_filename = {metadata.get('original_filename')}"
            )
            metadata.setdefault("quality_tags", "")
            if "year" not in locked_fields:
                metadata.setdefault("year", "")
            if "tmdb_id" not in locked_fields:
                metadata.setdefault("tmdb_id", "")
            # 注意：不在这里设置 season/episode 默认值
            # 因为会导致媒体类型误判（设了 season/episode 会被认为是电视剧）
            # 默认值应在 TMDB 搜索成功后根据实际结果设置

            # 8. 确定分类信息
            try:
                category_path = self._determine_category(metadata)
                # 解析分类路径：TV Shows/国产剧 -> base_category="TV Shows", sub_category="国产剧"
                parts = category_path.split("/")
                if len(parts) >= 2:
                    metadata["base_category"] = parts[0]
                    metadata["sub_category"] = parts[1]
                else:
                    metadata["base_category"] = parts[0] if parts else ""
                    metadata["sub_category"] = ""
                metadata["category_path"] = category_path
                logger.debug(f"分类信息: {category_path}")
            except Exception as e:
                logger.warning(f"确定分类失败: {e}")
                # 使用默认分类
                if metadata.get("media_type") == "movie":
                    metadata["base_category"] = "Movies"
                    metadata["sub_category"] = "外语电影"
                else:
                    metadata["base_category"] = "TV Shows"
                    metadata["sub_category"] = "国产剧"
                metadata["category_path"] = (
                    f"{metadata['base_category']}/{metadata['sub_category']}"
                )

            # 8.5 LLM 规则学习（AI 教程序识别）：
            # tv 且未提取出集号 + 中文剧名父目录 → 首次遇到即调一次 LLM 总结
            # 命名规律并固化 pattern，立即回填当前文件；后续同目录同类直接命中
            if metadata.get("media_type") == "tv" and not metadata.get("episode"):
                try:
                    _pp = Path(str(file_path)).parent
                    if _pp and _pp.name and re.search(r"[\u4e00-\u9fff]", _pp.name):
                        self._collect_episode_fail(file_path, metadata)
                except Exception as e:
                    logger.debug(f"LLM 规则学习触发失败: {e}")

            return metadata
        except Exception as e:
            import sys, os, traceback

            # 写入完整 traceback 到文件（绝对路径）
            try:
                log_path = "E:\\Project\\auto_rename\\extract_metadata_error.log"
                with open(log_path, "w", encoding="utf-8") as f:
                    traceback.print_exc(file=f)
                # 同时输出到 stderr（会被 pytest 捕获）
                traceback.print_exc()
            except:
                pass  # 忽略写入失败
            logger.error(f"提取元数据时发生未处理的异常: {e}", exc_info=True)
            # 确保返回必要的字段，包括 extension
            return {
                "show_name": getattr(file_path, "stem", "Unknown"),
                "original_filename": getattr(file_path, "name", "unknown"),
                "extension": getattr(file_path, "suffix", "").lstrip(".") or None,
                "season": 1,
                "episode": 1,
                "error": str(e),
            }

    def _extract_keywords(self, filename: str) -> str:
        """从文件名中提取关键词，如质量、来源等"""
        # 常见的质量标记和标签
        quality_markers = [
            r"(?:\b(?:HD|FHD|UHD|4K|1080p|720p|480p|360p|240p)\b)",
            r"(?:\b(?:HDR|SDR|HDR10|Dolby\s*Vision)\b)",
            r"(?:\b(?:x264|x265|h264|h265|HEVC|AVC|MPEG4)\b)",
            r"(?:\b(?:AAC|DTS|DDP|TrueHD|Atmos)\b)",
            r"(?:\b(?:BD|BDRip|BluRay|DVD|DVDRip|WEB|WEBRip|WEB-DL)\b)",
            r"(?:\b(?:REPACK|PROPER|INTERNAL)\b)",
            r"(?:\b(?:CHS|ENG|双语|字幕|中字|英字)\b)",
            r"(?:\b(?:AC3|DTS-HD)\b)",
            r"(?:\b(?:Netflix|Disney\+|HBO|Amazon|Prime|Apple\+|iTunes)\b)",  # 流媒体平台
        ]

        extracted_keywords = []

        # 提取所有匹配的关键词
        extracted_keywords = []

        # 从原始文件名中提取关键词，保留原始顺序
        original_filename = filename

        # 定义要提取的关键词模式，使用非字母数字边界匹配，支持点号、下划线和空格分隔
        # 优化顺序，先匹配长模式，避免短模式被重复匹配
        keyword_patterns = [
            r"(?:[^a-zA-Z0-9]|^)(2160p|4K|UHD|FHD|1080p|720p|480p|360p|240p|Ma10p|Ma10p_1080p)(?:[^a-zA-Z0-9]|$)",
            r"(?:[^a-zA-Z0-9]|^)(10bit|8bit|12bit)(?:[^a-zA-Z0-9]|$)",  # 色深
            r"(?:[^a-zA-Z0-9]|^)(\d+(?:\.\d+)?fps)(?:[^a-zA-Z0-9]|$)",  # 帧率 25fps/60fps/23.976fps
            r"(?:[^a-zA-Z0-9]|^)(Dolby\s*Vision|DoVi|DV|HDR10\+|HDR10|HDR|SDR)(?:[^a-zA-Z0-9]|$)",
            # 流媒体平台（完整名称和缩写）
            r"(?:[^a-zA-Z0-9]|^)(Netflix|NF|Disney\+|Disney|HBO|HBO\s*Max|Amazon|AMZN|Prime|Apple\+|Apple|iTunes)(?:[^a-zA-Z0-9]|$)",
            r"(?:[^a-zA-Z0-9]|^)(BDRip|BluRay|DVDRip|WEB-DL|WEB_DL|WEBRip|WEB|HDTV|BD|DVD)(?:[^a-zA-Z0-9]|$)",
            r"(?:[^a-zA-Z0-9]|^)(x265|x264|h265|h264|H\.265|H\.264|HEVC|AVC|MPEG4|x265_flac|x264_flac)(?:[^a-zA-Z0-9]|$)",
            r"(?:[^a-zA-Z0-9]|^)(DTS-HD|DTS_HD|TrueHD|Atmos|DDP|DTS|AAC|AC3|FLAC|flac)(?:[^a-zA-Z0-9]|$)",
            r"(?:[^a-zA-Z0-9]|^)(REPACK|PROPER|INTERNAL|LIMITED|UNCUT|EXTENDED)(?:[^a-zA-Z0-9]|$)",
            r"(?:[^a-zA-Z0-9]|^)(DIRECTORS\.CUT|THEATRICAL\.CUT|UNCENSORED|UNRATED)(?:[^a-zA-Z0-9]|$)",
            r"(?:[^a-zA-Z0-9]|^)(REMUX|RECODE|HYBRID|CR|HQ)(?:[^a-zA-Z0-9]|$)",
            r"(?:[^a-zA-Z0-9]|^)(CHS|ENG|双语|字幕|中字|英字)(?:[^a-zA-Z0-9]|$)",
        ]

        # 提取所有匹配的关键词
        all_matches = []
        for pattern in keyword_patterns:
            matches = re.finditer(pattern, original_filename, re.IGNORECASE)
            for match in matches:
                all_matches.append((match.start(), match.group(1)))

        # 按在文件名中出现的顺序排序
        all_matches.sort(key=lambda x: x[0])

        # 去重，保留第一次出现的关键词
        seen = set()
        unique_keywords = []
        for _, keyword in all_matches:
            if keyword.lower() not in seen:
                seen.add(keyword.lower())
                unique_keywords.append(keyword)

        # 用点连接关键词
        return ".".join(unique_keywords)

    @staticmethod
    def _is_garbage_show_candidate(candidate: str) -> bool:
        """判定候选剧名是否「不像剧名」（集数范围/纯数字/季集标记/纯分辨率/库根目录）。

        多级父目录向上查找补全时，中间层可能是集数范围目录
        （``1-100 4K`` / ``第1-100话`` / ``合集 全1-100话 4K``）或季目录
        （``Season 01`` / ``S01``），这些提取出的 show_name 是伪剧名，
        必须跳过继续向上级找真实剧名目录。
        """
        v = (candidate or "").strip().upper()
        if not v:
            return True
        # 单字符：首字母分类目录（如 \影视\电影\D\）或单字，不是剧名
        if len(v) <= 1:
            return True
        # 分类目录词（ACG 语境）：番剧/新番（与 fragment_keywords 对齐）
        if v in ("番剧", "新番", "日漫", "国漫", "美漫", "港漫"):
            return True
        if v in _LIBRARY_ROOT_WORDS:  # MOVIES / TV / 全集 / 合集 / SEASON …
            return True
        # 合集变体组合词：全季合集 / 全集打包 / XX合集 等
        if any(w in v for w in ("合集", "全集", "全季")):
            return True
        if re.fullmatch(r"\d{1,4}", v):  # 纯数字 / 年份
            return True
        # 集数范围：1-100 / 1-100 4K / 第1-100话 / 全1-100话 / 合集 全1-100话 4K
        if re.match(r"^\d+\s*-\s*\d+", v) or re.search(r"\d+\s*-\s*\d+\s*[集话話]", v):
            return True
        # 季/集标记目录：S01 / S01E01-24 / Season 1 / 第1季 / 第1集 / SP
        if (
            re.match(r"^S\d+(?:E\d+(?:-\d+)?)?$", v)
            or re.match(r"^第\d+[集话季]$", v)
            or re.match(r"^SEASON\s*\d+$", v)
            or re.match(r"^(?:SP|OVA|PV|NCOP|NCED|BD|CD)\d*$", v)
        ):
            return True
        # ⚙ 季节目录带修饰词："第一季 蓝光原盘REMUX 内封…字幕 年糕" /
        # "S01 1080p" / "Season 2 4K" 是「季节 + 压制描述」，不是剧名；
        # 纯 "第1季"/"S01"/"Season 1" 已被上面完整匹配规则覆盖。
        # 否则会被当 show_name 填进 metadata，导致 TMDB 主搜索拿季节词
        # 搜垃圾结果（实测 "第一季" 搜索返回 90 条任意剧并按人气误配
        # 土豆逗严肃科普 / 魔法使莎莉）
        if re.match(
            r"^(?:第[一二三四五六七八九十百千\d]+季|SEASON\s*\d+|S\d{1,2}(?:E\d+)?)",
            v,
        ):
            return True
        # 纯分辨率/格式：1080p / 4K / UHD / 720P
        if re.match(r"^\d+\s*[pPkK]", v) or v in (
            "4K",
            "UHD",
            "720P",
            "1080P",
            "2160P",
            "4320P",
        ):
            return True
        return False

    @staticmethod
    def _normalize_title_for_alias(text: str) -> str:
        """标题归一化（用于别名/译名比对）：小写 + 繁转简 + 仅保留字母数字汉字。"""
        if not text:
            return ""
        t = str(text).strip().lower()
        if ZHCONV_AVAILABLE:
            try:
                t = zhconv.convert(t, "zh-cn")
            except Exception:
                pass
        return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", t)

    def _candidate_has_alias(self, candidate: Dict, media_type: str, target_keys: set) -> bool:
        """候选条目（含 alternative_titles/translations 别名）是否命中目标搜索词。"""
        if not target_keys:
            return False
        base_titles = [
            candidate.get(k) or ""
            for k in ("name", "title", "original_name", "original_title")
        ]
        if not media_type:
            media_type = candidate.get("media_type") or "tv"
        cache_key = (media_type, candidate.get("id"))
        cached = self._alias_titles_cache.get(cache_key)
        if cached is not None:
            aliases = list(cached)
        else:
            aliases = list(base_titles)
            details = None
            try:
                if self.tmdb_client and candidate.get("id"):
                    if media_type == "tv":
                        details = self.tmdb_client.get_tv_details(
                            int(candidate["id"]),
                            append_to_response="alternative_titles,translations",
                        )
                    else:
                        details = self.tmdb_client.get_movie_details(
                            int(candidate["id"]),
                            append_to_response="alternative_titles,translations",
                        )
            except Exception as e:
                logger.debug(f"获取候选 {cache_key} 别名失败: {e}")
            if details:
                for _a in (details.get("alternative_titles") or {}).get(
                    "results", []
                ):
                    _t = _a.get("title") or _a.get("name")
                    if _t:
                        aliases.append(_t)
                for _tr in (details.get("translations") or {}).get(
                    "translations", []
                ):
                    _d = _tr.get("data") or {}
                    _t = _d.get("title") or _d.get("name")
                    if _t:
                        aliases.append(_t)
                self._alias_titles_cache[cache_key] = set(aliases)
        return any(
            self._normalize_title_for_alias(a) in target_keys for a in aliases if a
        )

    def _extract_with_regex(
        self, filename: str, keep_trailing_number: bool = False
    ) -> Dict:
        """Extract metadata using regular expressions."""
        logger.debug(f"_extract_with_regex: called with filename={filename}")
        # 预处理：将中文标点符号替换为标准标点符号
        # CJK 竖线（丨｜│ 等）是资源站/字幕组纯装饰分隔符（如 ``冬城丨猎凶``），
        # 真实剧名无空格（``冬城猎凶``），直接删除而非替换为空格
        base_name = (
            filename.replace("【", "[")
            .replace("】", "]")
            .replace("（", "(")
            .replace("）", ")")
            .replace("+", " ")
            .replace("：", ":")
            .replace("丨", "")
            .replace("｜", "")
            .replace("│", "")
        )
        # 中文剧名之间的点号是资源站装饰（如 ``凡人.修仙传（2020）`` → ``凡人修仙传``），
        # 真实剧名无点（TMDB 收录 ``凡人修仙传``），直接删除；英文点分隔
        # （``One.Piece`` / ``Demon.Slayer``）保留，不受影响
        base_name = re.sub(r"(?<=[\u4e00-\u9fff])\.(?=[\u4e00-\u9fff])", "", base_name)

        metadata = {
            "original_filename": filename,
            "season": None,
            "episode": None,
            "release_group": None,
        }

        # 提取文件基本信息
        name_only, ext = os.path.splitext(base_name)
        # 如果扩展名看起来不像视频扩展名（例如是从 [YTS.LT] 提取的 .lt]），则设为空
        video_extensions = [
            ".mp4",
            ".mkv",
            ".avi",
            ".mov",
            ".wmv",
            ".flv",
            ".srt",
            ".sub",
            ".idx",
            ".strm",
            ".iso",
            ".ts",
            ".m2ts",
            ".mts",
            ".vob",
            ".webm",
            ".mpg",
            ".mpeg",
            ".3gp",
            ".m4v",
        ]
        if ext.lower() not in video_extensions:
            ext = ""
        metadata["extension"] = ext.lower()

        # 提取关键词
        metadata["quality_tags"] = self._extract_keywords(name_only)

        # 提取tmdbid信息（支持 {tmdbid=123}/{tmdbid-123}/{tmdb-123}，
        # tmdb- 无 id 形态是 README 文档化的 tmdbid_suffix 约定）
        tmdbid_pattern = r"[\[\{]tmdb(?:id)?[=-](\d+)[\]\}]"
        tmdbid_match = re.search(tmdbid_pattern, name_only, re.IGNORECASE)
        if tmdbid_match:
            metadata["tmdb_id"] = tmdbid_match.group(1)

        # 提取年份信息
        year_patterns = [
            r"\((\d{4})(?:-\d{4})?\)",
            r"\.(\d{4})(?:-\d{4})?\.",
            r"\.(\d{4})(?:-\d{4})?\s",
            r"(?<!\d)(19\d{2}|20\d{2})(?!\d|[xXpP])",  # 匹配 19xx 或 20xx，且排除 1920x1080
        ]

        year_match = None
        for pattern in year_patterns:
            year_match = re.search(pattern, name_only)
            if year_match:
                metadata["year"] = year_match.group(1)
                break

        # ⚙ 片名以年份样数字开头时，不取它，取后面那个才是发行年份：
        # ``2001 A Space Odyssey 1968 USA BluRay Remux ...`` 的首个 2001 属于
        # 片名本体（TMDB 收录名 ``2001: A Space Odyssey``），若把 2001 当年份，
        # 标题会被砍成 ``A Space Odyssey``/父目录的 ``太空漫游``，且后续所有
        # TMDB 搜索都带 year=2001（真实条目 1968）——年份噪音过滤会把整批候选
        # 判为噪音，识别必然失败。仅当名字以年份样数字开头、且后面还有另一个
        # 年份样数字时才覆盖（``2012.mkv`` / ``1917.2019.2160p`` 不受影响）。
        _lead_title_year = re.match(
            r"(?:19|20)\d{2}(?!\d|[xXpP])\D.*?((?:19|20)\d{2})(?!\d|[xXpP])",
            name_only,
        )
        if _lead_title_year:
            metadata["year"] = _lead_title_year.group(1)
            logger.debug(f"片名以年份样数字开头，改用后一个年份: {metadata['year']}")

        # 清理文件名，用于搜索
        cleaned_name = self._clean_filename_for_search(base_name)
        metadata["cleaned_name"] = cleaned_name

        # 演唱会/音乐会特判：演唱会固定为 movie 类型（TMDB 演唱会收录为 movie 条目）。
        # 剧集 pattern 会把演唱会名里的杂数字误当季集号：
        #   "25周年演唱会" 的 25 → 季号、"Touch Mi 2" 的 2 → 集号、
        #   "Deep V" 的 V → 罗马季号 5
        # 因此跳过季集提取，只保留歌手 + 演唱会名（数字/周年/英文全保留，
        # 它们可能是演唱会名的一部分，如 TMDB 收录 "周慧敏 Deep V 25周年演唱会"）；
        # 仅当文件名无真正的季集标记（SxxExx/第N集/EP）时触发
        if re.search(r"(?i)演唱会|音樂會|音乐会|concert", name_only) and not re.search(
            r"(?i)(?:(?:^|[.\s_\-\[\(])S\d{1,2}E\d+|第\d+[集话話期]|EP\d+|(?:^|[.\s])E\d{1,4}(?=[.\s\-\[\(\)]|$))",
            name_only,
        ):
            concert_name = re.sub(r"\s*\(\d{4}(?:-\d{4})?\)\s*", " ", name_only)
            concert_name = re.sub(r"\[[^\]]*\]", " ", concert_name)
            _cm = re.search(
                r"\s*(?:\d{3,4}p|[24]k|x264|x265|h\.?264|h\.?265|hevc|"
                r"bluray|bdrip|web-dl|webrip|dvd|aac|dts|ac3|flac|iso)\b",
                concert_name,
                re.IGNORECASE,
            )
            if _cm:
                concert_name = concert_name[: _cm.start()]
            concert_name = (
                re.sub(r"\s+", " ", concert_name).strip().strip("-. ").strip()
            )
            if concert_name:
                metadata["show_name"] = concert_name
                metadata["media_type"] = "movie"
                logger.info(f"演唱会特判: show_name={concert_name!r}, media_type=movie")
                return metadata

        # Common patterns
        # Special pattern for French/foreign movie formats with . and - separators
        # Like: Je.Navais.Que.Le.Neant.-.Shoah.Par.Lanzmann.2025.1080p.BluRay.x264.AAC5.1-[YTS.LT]
        patterns = [
            # -3. 中英双语标题格式：匹配 "[中文标题].英文标题.年份.技术信息" 格式
            # 如：[我是卧底].I'm.Undercover.2026.2160p.60fps.HQ.WEB-DL.HEVC.10bit.AV3A5.1.4.7Audios-QHstudIo.mp4
            # 如：[流浪地球].The.Wandering.Earth.2019.1080p.BluRay.x264.mp4
            # 特点：方括号中文标题 + 点号分隔英文标题 + 年份 + 技术信息
            r"^\[(?P<show_name>[\u4e00-\u9fff]+)\]\.(?P<en_title>[A-Za-z0-9'\.\s]+?)\.(?P<year>\d{4})\.(?:2160p|4K|UHD|FHD|1080p|720p|480p|360p|240p)",
            # -2. 空格分隔的外语电影模式：匹配 "片名 年份 分辨率 语言 技术信息 发布组" 格式
            # 如：Kokuho 2025 1080p Japanese WEB-DL HC HEVC x265 BONE.mkv
            # 如：The Last Viking 2025 1080p Danish WEB-DL HEVC x265 5.1 BONE.mkv
            # 如：Spirited Away 2001 1080p Japanese BluRay x264-REPACK.mkv
            # 特点：空格分隔，年份在片名后，包含语言标识和技术信息
            r"^(?P<show_name>[A-Za-z][A-Za-z0-9\s\']+)\s+(?P<year>\d{4})\s+(?:2160p|4K|UHD|FHD|1080p|720p|480p|360p|240p)(?:\s+(?:Japanese|Chinese|English|Korean|Spanish|French|German|Italian|Portuguese|Russian|Danish|Swedish|Norwegian|Finnish|Polish|Dutch|Czech|Hungarian|Turkish|Greek|Arabic|Hindi|Thai|Vietnamese|Indonesian|Malay|Filipino))?(?:\s+(?:WEB-DL|WEBRip|BluRay|BDRip|DVDRip|DVD|HDTV))(?:\s+(?:HC|REPACK|PROPER|INTERNAL))?(?:\s+[A-Z][A-Za-z0-9\s\-\.\.0-9]+)?$",
            # -1. 中文电影专用模式：匹配 "片名.分辨率.语言标签[网站信息].扩展名" 格式
            # 如：特工迷阵.1080p.HD中英双字[最新电影www.5266ys.com].mp4
            # 如：肖申克的救赎.720p.中英双字[电影天堂www.dytt8.net].mkv
            # 如：复仇者联盟.4K.中英双字.mp4
            # 如：内幕.2160p.国粤双语.HD中字无水印[最新电影www.5266ys.com].mp4
            # 这个模式优先级最高，专门处理中文PT/电影站资源
            # 注意：使用 name_only（不含扩展名）进行匹配，所以正则不需要匹配扩展名
            r"^(?P<show_name>[\u4e00-\u9fff\w\s]+)[.\-](?:2160p|4K|UHD|FHD|1080p|720p|480p|360p|240p)(?:[.\-][^\[\]]+)?(?:\[.*?\])?$",
            # 0.12 匹配中文目录格式 "剧名 第X季(年份)" - 如 "仙武传 第3季(2024)"
            r"^(?P<show_name>[\u4e00-\u9fff\w\s]+?)\s*第(?P<season_cn>[一二三四五六七八九十\d]+)季\s*\((?P<year>\d{4})\)",
            # 0.13 匹配中文目录格式 "剧名(年份)" - 如 "仙武传(2024)"
            # 匹配 Show Name 加上年份（如 Wednesday（2025）E01.mkv）
            # 年份后允许可选裸 E 集号（E01），否则 "Wednesday(2025)E01" 的
            # E01 无任何 pattern 提取 → episode=None → _ensure_season 提前
            # return，导致年份反推季号不执行
            r"^(?P<show_name>[\u4e00-\u9fff\w\s]+?)\s*\((?P<year>\d{4})\)(?:\s*E(?P<episode>\d{1,4}))?",
            # 裸数字集号 + 质量标签/发布组（如 "08 4K-Muying.mp4" / "12.1080p.H265.mkv"）
            # 限制：1-2 位数字 + 紧跟质量词，避免误伤电影年份名/3 位电影名
            # （"1917 4K.mkv" 的 1917 / "100 4K.mkv" 的 100 是电影名）；
            # 3 位以上集号（"189 4K_V2.mp4" 的 189）由 FilenameParser L2
            # 路径上下文处理（需中文剧名父目录）
            r"(?:^|[/\\])(?P<episode>\d{1,2})(?:\s*[.\-\s]+(?:4K|UHD|FHD|2160p|1080p|720p|480p|360p|240p|WEB-?DL|WEBRip|BDRip|BluRay|HDTV|HEVC|H\.?26[45]|x26[45]|AAC|DTS|AC3|DD5\.1|Ma10p|10bit|HDR|V\d+)(?!\s*\d{4}))",
            # 0.10 匹配 "数字-数字 剧名(年份)/SxxExx" 格式（如 6-2神国之上(2025)/S01E05）- 最高优先级
            r"^(?P<prefix>\d+-\d+)?(?P<show_name>[\u4e00-\u9fff\w\s\.\-]+?)\s*\((?P<year>\d{4})\)[\/\\]S(?P<season>\d+)E(?P<episode>\d+)",
            # 0.11 匹配 "数字-数字 剧名(年份)SxxExx" 格式（无分隔符）
            r"^(?P<prefix>\d+-\d+)?(?P<show_name>[\u4e00-\u9fff\w\s\.\-]+?)\s*\((?P<year>\d{4})\)\s*S(?P<season>\d+)E(?P<episode>\d+)",
            # 0.9 Special pattern for [Group][Type][ShowName][EnglishName][Year][Episode][Tags].mp4 (GM-Team style)
            # Like: [GM-Team][国漫][遮天][Shrouding the Heavens][2023][142][AVC][GB][1080P].mp4
            r"^\[[^\]]+\]\s*\[[^\]]+\]\s*\[(?P<show_name>[^\]]+)\]\[[^\]]+\]\[(?P<year>\d{4})\]\[(?P<episode>\d{1,4})\]",
            # 0.0 特殊模式：匹配纯中文标题（不含发布组、季号、集号）- 如 "为了所有的女孩.mkv"
            r"^(?P<show_name>[\u4e00-\u9fff]+)\.[a-z0-9]+$",
            # 0.0.1 匹配带年份的纯中文标题 - 如 "为了所有的女孩.2021.mkv"
            r"^(?P<show_name>[\u4e00-\u9fff]+)[.\s]*(?P<year>\d{4})\.[a-z0-9]+$",
            # 0.0.2 匹配点号分隔的简单英文标题：如 "The.Secret.Agent.mkv"
            # 只匹配纯字母，避免匹配 S01E01 格式
            r"^(?P<show_name>[A-Za-z']+(?:\.[A-Za-z']+)*)\.[a-z0-9]+$",
            # 0.0.3 带年份的简单格式：如 "Forrest.Gump.1994.mkv"；
            # 撇号（A.Bug's.Life / Kiki's / O'Brien）曾导致 show_name 缺失
            r"^(?P<show_name>[A-Za-z']+(?:\.[A-Za-z']+)*)\.(?P<year>\d{4})\.[a-z0-9]+$",
            # 0.0.4 英文点分隔 + 年份 + 质量长尾（REMUX/多音轨）：
            # A.Bug's.Life.1998.2160p.BluRay.REMUX.HEVC.DTS-HD.MA.TrueHD.7.1.Atmos.mkv
            # 0.0.3 的 `\.[a-z0-9]+$` 只能处理单段质量标签，长尾会 miss
            r"^(?P<show_name>[A-Za-z']+(?:\.[A-Za-z']+)*)\.(?P<year>\d{4})\.[a-z0-9]+(?:[.\-][a-zA-Z0-9.\-]+)*$",
            # 0. Special pattern for standard anime release format: [Group][ShowName][Episode][...].mp4
            # Like: [DMHY][Black_Clover][170][720p][x264_aac][cht].mp4
            r"^\[(?P<release_group>[^\]]+)\]\s*\[(?P<show_name>[^\]]+)\]\s*\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]",
            # 0. Special pattern for bracket-format anime: [Group][ShowName][48][GB][1080P][x264_AAC].mp4
            r"^\[[^\]]+\]\s*\[(?P<show_name>[^\]]+)\]\s*\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]",
            # 0.0.1 Special pattern for [Group] [ShowName] - Episode [TechInfo] format (Chinese brackets converted)
            # Like: [ANi] [我推的孩子] - 33 [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4
            r"^\[[^\]]+\]\s*\[(?P<show_name>[^\]]+)\]\s*-\s*(?P<episode>\d{1,4}(?:-\d{1,4})?)\s*\[",
            # 0.1 Special pattern for bracket-format anime with season: [Group][ShowName][S2][12][...]
            r"^\[[^\]]+\]\s*\[(?P<show_name>[^\]]+)\]\s*\[S(?P<season>\d+)\]\s*\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]",
            # 0.1.1 Special pattern for bracket-format anime with underscore season: [Group][ShowName_2][12][...]
            # Like: [KTXP+LKSUB][Baka_Test_Shoukanjuu_2][03][GB_CN][AV1_opus][1080p][Remaster].mkv
            r"^\[[^\]]+\]\s*\[(?P<show_name>[^\]]+?)_(?P<season>[1-9]|1\d|20)(?!(?:th|nd|rd|st))\]\s*\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]",
            # 0.2 Special pattern for anime with episode title: [Group][Detective Conan_30th_1hSP][1187][Episode Title][...].mp4
            r"^\[[^\]]+\]\s*\[(?P<show_name>[\w\s]+?)(?:_\d+(?:th|nd|rd|st)?(?:_?\d+h(?:SP)?)?)?\]\s*\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]",
            # 0.3 Special pattern for anime with full episode info: [Group][Show_30th_1hSP][1187][Episode Title][BIG5][2160P][20260103].mp4
            r"^\[[^\]]+\]\s*\[(?P<show_name>[\w\s]+?)(?:_\d+(?:th|nd|rd|st)?(?:_?\d+h(?:SP)?)?)?\]\s*\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]\s*\[Episode\s+[^\]]+\]",
            # 0.4 Special pattern for [Group] Show Name [集号] format (no extra brackets around show name)
            r"^\[(?P<release_group>[^\]]+)\]\s*(?P<show_name>[^\[]+?)\s*\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]",
            # 0.5 Special pattern for [Group][Show][Omnibus_03(36.5)][1080p].mkv format
            r"^\[[^\]]+\]\s*\[(?P<show_name>[^\]]+)\]\s*\[Omnibus[_\s]*\d+(?:\(\d+(?:\.\d+)?\))?\]",
            # 0.5.1 Fallback for Omnibus format without episode capture
            r"^\[[^\]]+\]\s*\[(?P<show_name>[^\]]+)\]\s*\[Omnibus",
            # 0.6 Special pattern for [Group][Chinese/English Show][1080p].mp4 format
            r"^\[[^\]]+\]\s*\[(?:[^\]]+/)?(?P<show_name>[^\]]+)\]\s*\[",
            # 0.6 Special pattern for [Group] Show Name [集号][其他标签] 格式
            r"^\[(?P<release_group>[^\]]+)\]\s*(?P<show_name>[^\[]+?)\s*\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]\s*\[",
            # 0.7 Special pattern for Show.Name.EPxx.quality-Group.mkv format
            r"^(?P<show_name>[^\-]+?)\.EP(?P<episode>\d{1,4})(?:[.\s]+[^\-]+)*\-(?P<release_group>[^\.]+)$",
            # 0.8 Special pattern for Show.Name.EPxx.quality-Group.mkv format (alternative)
            r"^(?P<show_name>.+?)\.EP(?P<episode>\d{1,4}).*\-(?P<release_group>[A-Za-z]+)$",
            # 0. 中英双语剧集格式：剧名+季号.英文译名.SxxExx.年份.质量...
            # 如：刘老根1.Liu.Lao.Gen.S01E11.2002.2160p.WEB-DL.H265.AAC-HHWEB
            # 如：乡村爱情9.Love.of.Village.S03E08.2021.1080p.WEB-DL...
            r"(?:^|[\\/])(?P<show_name_cn>[\u4e00-\u9fff]+?)(?P<cns_season>\d+)[._](?P<en_title>[A-Za-z0-9._]+?)[._]S(?P<season>\d+)E(?P<episode>\d+)",
            # 0.8.5 匹配独立 E## 剧集标记格式（无 S## 前缀）
            # 如：The.Untold.Story.of.Tibet.2013.E32.1080p-WEB-DL...
            # 如：Show.Name.E01.1080p.BluRay.x264-GROUP
            # 要求 E 前后是点/空格/分隔符，避免误匹配单词中的 E
            r"^(?P<show_name>.+?)[.\s][Ee](?P<episode>\d{1,4})(?=[.\s\-\[\(]|$)",
            # 0. Special pattern for dot-and-hyphen separated movie titles with quality tags
            r"^(?P<show_name>[\w\s\.\-]+?)\s*[\(\[]?\d{4}[\)\]]?\s*(?:\.[\w\-]+)+(?:\-[\w\.\[\]]+)?$",
            # Movie-specific patterns - 电影专用匹配模式
            # 匹配带发布组、年份、技术信息和语言标签的电影格式
            r"^\[(?P<release_group>[^\]]+)\]\s*(?P<show_name>[^\(]+?)\s*\((?P<year>\d{4})\)\s*(?:\([^\)]+\))+\s*(?:(?P<language>[A-Z]+)\s*)?\[[^\]]+\]",
            # 匹配带发布组和年份的电影格式
            r"^\[(?P<release_group>[^\]]+)\]\s*(?P<show_name>[^\(]+?)\s*\((?P<year>\d{4})\)\s*(?:\([^\)]+\))+",
            # 2.5 匹配点分隔的电影格式 (731.Operation.Cherry.Blossoms.at.Night.2025.2160p.WEB-DL.H265.DTS.mkv)
            # 兼容使用 . 和 - 作为分隔符的文件名，如 Je.Navais.Que.Le.Neant.-.Shoah.Par.Lanzmann.2025.1080p.BluRay.x264.AAC5.1-[YTS.LT]
            r"^(?P<show_name>[\w\s\.\-]+?)[.\-](?P<year>\d{4})[.\-][^\-]+(?:\-[^\-]+)*$",
            # 2.6 匹配简化的点分隔电影格式 (电影名称.年份)
            r"^(?P<show_name>[\w\s\.\-]+?)[.\-](?P<year>\d{4})[.\-]",
            # 1. Show Name Season 01 Episode 01
            r"^(?P<show_name>.*?)[. ]?S(?P<season>\d+)E(?P<episode>\d+)",
            # 1.5. 匹配季节-only 格式（如 Downton.Abbey.S06.1080p.BluRay.x264...）
            r"^(?P<show_name>[A-Za-z][A-Za-z0-9\s\.]*?)[. ]S(?P<season>\d+)(?:\.|$)",
            # 1.8. 匹配 "Season X Episode Y" 格式（如 The Office Season 3 Episode 22）
            r"(?P<show_name>.*?)\s*Season\s*(?P<season>\d+)\s+Episode\s*(?P<episode>\d+)",
            # 2. Season patterns (English & Chinese)
            r"(?P<show_name>.*?)\s*Season\s*(?P<season>\d+)",
            r"(?P<show_name>.*?)\s*(?P<season>\d+)(?:st|nd|rd|th)\s*Season",
            r"(?P<show_name>.*?)\s*第(?P<season_cn>[一二三四五六七八九十\d]+)季",
            r"\[(?P<show_name>[^\]]+?)\s+第(?P<season_cn>[一二三四五六七八九十\d]+)季\]",
            # 日文"之章"格式（如"炎炎消防隊 參之章"、"进击的巨人 二之章"）
            # 支持简体数字、繁体大写数字（壹贰參肆伍陆柒捌玖拾）和阿拉伯数字
            r"(?P<show_name>.*?)\s*(?P<season_jp>[壹贰參肆伍陆柒捌玖拾一二三四五六七八九十\d]+)之章",
            # 2.5 匹配 "赘婿.第1季.E02" 格式（中文季号 + 点 + E集号）
            r"^(?P<show_name>.+?)第(?P<season_cn>\d+)季\.[Ee][Pp]?(?P<episode>\d+)",
            # 2.5.1 匹配 "剧名第X季Y" 格式（中文季号 + 直接跟数字作为集号，如 "在地下城寻求邂逅有错吗第1季13"）
            r"^(?P<show_name>.+?)第(?P<season_cn>\d+)季(?P<episode>\d{1,4})(?:\s|\.|\[|$)",
            # 模式 A: 较长的或不常见的罗马数字 (II-IX, V, VI...) 允许后随空格、中横杠、下划线或中文附属标题
            # 修改: 使用正向预查允许罗马数字后面跟下划线、点或空格，以匹配 "36小時II_01" 格式
            # 添加前向否定断言，确保罗马数字前面不是字母，避免将 iT.WEB-DL 中的 V 误识别为第5季
            r"(?P<show_name>.*?)(?<![a-zA-Z])(?P<roman_season>VIII|VII|VI|III|II|IX|IV|V)(?=[_.:\-\s]|$)",
            # 模式 B: 极其高频误触的单字母英文字典 (X, I) 要求后随必须是文件末尾或元数据标记。
            # 原因: show_name 必须至少 1 个字符（.+?），避免把开头的独立 "X"（如电影标题 "X"）误识别成罗马数字季号；
            #   (?<![a-zA-Z0-9]) 前面必须是非字母数字字符，避免误识别如 IQIYI 中的 I
            r"(?P<show_name>.+?)(?<![a-zA-Z0-9])(?P<roman_season>X|I)(?=[_.:\-\[\(]|$)",
            # 模式 C: 罗马数字季号 + 下划线 + 集号 (如 "On Call 36小時II_01")
            r"(?P<show_name>.*?)(?P<roman_season>VIII|VII|VI|III|II|IX|IV|V)_(?P<episode>\d{1,3})",
            # 2.5 匹配 "Show Name S2 - 01" 格式（季号在集号前面，用空格分隔）- 必须在 "Show Name - 09" 之前
            r"^(?P<show_name>(?!^\d+$)[A-Za-z][A-Za-z0-9\s\-\'\.]+?)\s+S(?P<season>\d+)\s*-\s*(?P<episode>\d{2,3})",
            # 2.6 匹配 "[Release Group] Show Name S2 - 01" 格式（带字幕组前缀的 S2 - 01 格式）
            r"^\[[^\]]+\]\s*(?P<show_name>(?!^\d+$)[A-Za-z][A-Za-z0-9\s\-\'\.]+?)\s+S(?P<season>\d+)\s*-\s*(?P<episode>\d{2,3})",
            # 2.7 匹配 "[Release Group] Show Name S3 [01]" 格式（S和集号在方括号中）
            r"^\[[^\]]+\]\s*(?P<show_name>(?!^\d+$)[A-Za-z][A-Za-z0-9\s\-\'\.]+?)\s+S(?P<season>\d+)\s+\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]",
            # 2.8 匹配 "数字-数字 剧名(年份)/SxxExx" 格式（如 6-2神国之上(2025)/S01E05）- 优先级高
            r"^(?P<prefix>\d+-\d+)?(?P<show_name>[\u4e00-\u9fff\w\s\.\-]+?)\s*\((?P<year>\d{4})\)[\/\\]S(?P<season>\d+)E(?P<episode>\d+)",
            # 2.9 匹配 "数字-数字 剧名(年份)SxxExx" 格式（无分隔符）- 优先级高
            r"^(?P<prefix>\d+-\d+)?(?P<show_name>[\u4e00-\u9fff\w\s\.\-]+?)\s*\((?P<year>\d{4})\)\s*S(?P<season>\d+)E(?P<episode>\d+)",
            # 1. Show Name Season 01 Episode 01
            r"^(?P<show_name>.*?)[. ]?S(?P<season>\d+)E(?P<episode>\d+)",
            # 匹配 Show Name - 09 (严格限制show_name不能只含数字)
            # episode 后允许 END/Fin 完结后缀（如 "[jibaketa]剧名 - 10 END (...)"）
            # `\s+-` 要求横杠前至少一空格：电影音轨/发布组后缀（"5.1-404.mkv" /
            # "DTSHD-MA-1.iso"）无空格，不得当横杠集号
            r"^(?:\[[^\]]+\])?\s*(?P<show_name>(?!^\d+$)(?:[^\-]|\-(?!\d{2,3}(?:\s|\.|\[|$)))+?)\s+-\s*(?P<episode>\d+(?:-\d+)?)\s*(?:\[|\(|\)|END\b|Fin\b|$)",
            # 2.4 匹配 "Show.Name.EP03.1080p...-ReleaseGroup" 格式（如 Kurosaki.san.no...EP03.1080p.HULU.WEB-DL.AAC2.0.H.264-MagicStar）
            r"^(?P<show_name>.+?)[.\s]*[Ee][Pp](?P<episode>\d+)[.\s]*[^\s]+-(?P<release_group>[A-Za-z]+)$",
            # 匹配 Show Name EP09 / Ep09 / Show.Name.EP09 (严格限制show_name不能只含数字，支持点分隔)
            r"^(?:\[[^\]]+\])?\s*(?P<show_name>(?!^\d+$).*?)(?=[.\s]*(?:EP|Ep|第)[.\s]*\d)[.\s]*(?:EP|Ep|第)[.\s]*(?P<episode>\d+(?:-\d+)?)[.\s]*(?:[集话話期])?[.\s]*(?:\[|\(|$)",
            # 修复：匹配 "Spy x Family 2 - 05" 格式 (季号在集号前面，用空格分隔)
            r"^(?P<show_name>(?!^\d+$).+?)\s+(?P<season>\d+)\s*-\s*(?P<episode>\d{2})(?:\s|\.|\[|$)",
            # --- 常用 BT 资源/动漫格式匹配 ---
            # 匹配 [字幕组] Show Name 2 [09] 格式（标题末尾数字为季号，集号在方括号中）
            r"^\[[^\]]+\]\s*(?P<show_name>[A-Za-z][A-Za-z0-9\s]+?)\s+(?P<season>\d+)\s*\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]",
            # 匹配 [VCB-Studio] Show Name [12] 或 [denisplay] Detective Conan Movie 12 - Full Score of Fear (2008) [20th] 等格式
            r"^\[[^\]]+\]\s*(?P<show_name>.*?)\s*(?:\(\d{4}\))?\s*(?:\[[^\]\d]+\])?\s*\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]",
            # 匹配 [VCB-Studio] Show Name [OVA03] 等OVA格式
            r"^\[[^\]]+\]\s*(?P<show_name>.*?)\s*\[OVA(?P<episode>\d{1,4})\]",
            # 匹配 Show Name [OVA03] 等不带字幕组的OVA格式
            r"^(?P<show_name>(?!^\d+$).*?)\s*\[OVA(?P<episode>\d{1,4})\]",
            # 匹配 Show Name [12][...] (严格限制show_name不能只含数字)
            r"^(?P<show_name>(?!^\d+$).*?)\s*\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]",
            # 匹配纯中文标题 + 空格 + 集号（如 "大正偽婚～替身新娘與軍服的猛愛 8"）
            # 要求 show_name 至少含一个中文字符：Toy Story 2 / Gremlins 2 /
            # Spider Man 3 的续集号是英文+空格+数字，不得误当集号；
            # 数字后紧跟英文单词（双标题电影如 "小精灵2 Gremlins 2"）也不是集号；
            # 数字后跟 .年份 或 (年份)（"误杀瞒天记 2.2022" / "地球上的星星 2 (2025)"
            # 电影续集号+年份）也不是集号
            r"^(?P<show_name>(?=.*[\u4e00-\u9fff])[\u4e00-\u9fff\u3000-\u303f\w\s～]+?)(?:(?<=[\u4e00-\u9fff])|(?<=[IVXLCDM]))\s+(?P<episode>\d{1,4})(?!\s+(?:[A-Za-z]|-))(?!\.\d{4})(?!\s*\(\d{4}\))(?:\s|$|\.)",
            # 匹配 剧名 22 [GB] (空格集号，严格限制show_name不能只含数字且不含年份，且集号必须小于1000)
            # 添加年份前向否定断言，避免将年份误识别为集号；要求整行含中文字符，
            # 排除 Toy Story 2 这类英文电影续集号；数字后跟英文单词（双标题电影）也排除；
            # 数字后跟 .年份 或 (年份)（"误杀瞒天记 2.2022" / "地球上的星星 2 (2025)"）也排除
            r"^(?:\[[^\]]+\]\s+)?(?P<show_name>(?!^\d+$)(?=.*[\u4e00-\u9fff])[\u4e00-\u9fff\w\s]+?(?<!\d{4}))(?:(?<=[\u4e00-\u9fff])|(?<=[IVXLCDM]))\s+(?P<episode>\d{1,3}(?:-\d{1,3})?)(?!\s+(?:[A-Za-z]|-))(?!\.\d{4})(?!\s*\(\d{4}\))(?<!\d{4})(?:\s|$)",
            # 匹配 [Nekomoe kissaten][Watashi wo Tabetai, Hitodenashi][12][1080p][JPSC] 格式
            r"^\[[^\]]+\]\s*\[(?P<show_name>[^\]]+)\]\s*\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]",
            # 基础降级模式 (只抓集号，添加年份排除)
            # 匹配 [Doomdos] - 请吃红小豆吧！新年快乐 - 第06话 - [1080P] 这种格式
            # 优先匹配格式：[字幕组] - 剧名 - 副标题 - 第X话
            # 策略：提取第一个 "-" 和第二个 "-" 之间的内容作为剧名（如果有副标题）
            r"^(?:\[[^\]]+\])?\s*-\s*(?P<show_name>[^\-]+?)(?:\s*-\s*(?!第\d+[话話])[^\-]+)*\s*-\s*第(?P<episode>\d+(?:-\d+)?)[话話]",
            # 匹配 [Doomdos] - 荒古恩仇录·破 风篇 - 第32话 - [1080P] 这种格式（备选模式）
            r"^(?:\[[^\]]+\])?\s*(?P<show_name>(?!^\d+$).*?)\s*-\s*第(?P<episode>\d+(?:-\d+)?)[话話]\s*",
            r"(?<!\d{4})第(?P<episode>\d+(?:-\d+)?)集",
            r"(?<!\d{4})第(?P<episode>\d+(?:-\d+)?)[集话話期]",
            r"(?<!\d{4})EP(?P<episode>\d+(?:-\d+)?)",
            r"(?<!\d{4})\[(?P<episode>\d{1,4}(?:-\d{1,4})?)\]",
            # 匹配 #01 或 #1 格式 (如 [AI-Raws] 魔神英雄伝ワタル2 #01)
            r"(?P<show_name>.*?)\s*#(?P<episode>\d{1,4})(?:$|\s|\.|\[|\()",
        ]

        match_found = False
        for i, pattern in enumerate(patterns):
            # 使用 name_only（不含扩展名）进行正则匹配
            match = re.search(pattern, name_only, re.IGNORECASE)
            if match:
                match_data = match.groupdict()

                # 罗马数字在电影系列标注中不是季号：
                # Star.Wars.Episode.IV / Back.To.The.Future.Part.II / Rocky.II /
                # Mission.Impossible.III / V.for.Vendetta / DTS-X.7.1 音频 / .x.mkv 音轨
                # 只要文件名带年份且无任何剧集标记，罗马数字就是电影续集编号，
                # 跳过该 pattern（不设 season，避免 movie 被误判成 tv）
                if (
                    match_data.get("roman_season")
                    and metadata.get("year")
                    and not re.search(
                        r"(?i)(?:\bS\d{1,2}E\d+(?:\b|[^a-zA-Z])|第\d+[集话季話]|EP\d+|(?:^|[.\s])E\d{1,4}(?=[.\s\-\[\(\)]|$)|\d+[话話]|(?<![A-Za-z])\s*-(?!\d{1,2}[a-zA-Z])\s*(?!\d{3,4}[pPkK])\d{1,3}(?!\d{4})(?!\.\d))",
                        base_name,
                    )
                ):
                    logger.debug(
                        f"电影系列标注中的罗马数字（{match_data['roman_season']}），"
                        f"跳过 season 提取: {name_only[:60]}"
                    )
                    continue

                # show_name 含 SxxExx 但本 pattern 未提取季集（如年份 pattern 先匹配
                # "Tom.and.Jerry.S01E30.Dr.Jekyll.and.Mr.Mouse.1947..." 把剧集标记+
                # 副标题一并吞进 show_name）：跳过，交给后面的 SxxExx pattern 正确提取
                if re.search(r"(?i)S\d+E\d+", match_data.get("show_name", "")) and not (
                    match_data.get("season") and match_data.get("episode")
                ):
                    logger.debug(
                        f"show_name 含剧集标记但未提取季集，跳过: {name_only[:60]}"
                    )
                    continue

                # episode 为 0（如 "命运石之门 0" / "Code Geass 0" 的 0）是标题续作
                # 编号/版本号，不是集号（剧集从 1 开始）；"02"/"03" 仍保留。
                # 但显式季/集标记里的 E00 是合法的（特别篇/试播集），
                # 如 ``Show.S01E00.2026.mkv`` / ``Show.E00.mkv`` 绝不能跳过
                _ep_raw = match_data.get("episode")
                _ep_str = str(_ep_raw).strip() if _ep_raw is not None else ""
                _is_explicit_zero = _ep_str != "" and _ep_str.lstrip("0") == "" and bool(
                    match_data.get("season")
                    or re.search(
                        rf"(?i)(?:^|[\s._\-\[\(])e{re.escape(_ep_str)}(?=$|[\s._\-\]\)])",
                        base_name,
                    )
                )
                if _ep_str.lstrip("0") == "" and _ep_str != "" and not _is_explicit_zero:
                    logger.debug(f"episode 为 0 不当集号，跳过: {name_only[:60]}")
                    continue

                # 4 位年份数字（19xx/20xx）不当集号："1917 4K.mkv" 的 1917 是电影
                # 年份名（裸数字集号 pattern 已排除，这里是其他 pattern 的兜底保护）
                if match_data.get("episode") and re.match(
                    r"^(?:19|20)\d{2}$", str(match_data["episode"])
                ):
                    logger.debug(
                        f"episode 为 4 位年份数字不当集号，跳过: {name_only[:60]}"
                    )
                    continue

                # 验证：如果文件名包含电影常见技术标签（如分辨率+编码），
                # 且只有集号没有季号（如 "Jurassic Park 3"），
                # 那么这个数字很可能是电影系列编号而非集号
                has_movie_tech_tags = re.search(
                    r"(?i)(2160p|4k|uhd|fhd|1080p|720p|480p|360p|240p).*(?:x264|x265|h264|h265|hevc|xvid|divx|aac|dts|ddp|ac3)",
                    base_name,
                )
                has_episode_only = match_data.get("episode") and not match_data.get(
                    "season"
                )
                try:
                    episode_num = int(match_data.get("episode", 0))
                except (TypeError, ValueError):
                    # 区间集号（如目录名 ``第1-100话`` 的 episode="1-100"）
                    # 不是合法整数，置 0 避免中断识别流程
                    episode_num = 0
                # 小数字（1-9）作为集号更可疑
                is_suspicious_episode = has_episode_only and 1 <= episode_num <= 9
                if is_suspicious_episode and has_movie_tech_tags:
                    # 检查匹配后面是否紧跟年份（如 "Jurassic Park 3 2001"）
                    # 如果是，说明这个数字是电影系列编号而非集号
                    remaining_after_match = name_only[match.end() :]
                    # 排除分辨率标签：1080P/2160P 的 1080/2160 不是年份。否则
                    # "[ANi] 剧名 - 01 [1080P]..." 的 1080 被误判为年份 → 跳过
                    # 正确匹配 → 兜底把整个文件名当 show_name、episode=None
                    year_after = re.match(
                        r"\s*(19\d{2}|20\d{2})(?!\s*[pPkK])",
                        remaining_after_match,
                    )
                    if year_after:
                        # 这很可能是电影系列编号（如 Jurassic Park 3 2001），跳过这个匹配
                        continue

                # 处理中文季号转换
                if "season_cn" in match_data and match_data["season_cn"]:
                    cn_val = match_data["season_cn"]
                    digit = self._chinese_to_digit(cn_val)
                    if digit:
                        match_data["season"] = str(digit)

                # 处理中英双语剧集：提取中文剧名、去除 cns_season 中的季号
                if "show_name_cn" in match_data and match_data["show_name_cn"]:
                    match_data["show_name"] = match_data.pop("show_name_cn")
                    match_data.pop("cns_season", None)
                    match_data.pop("en_title", None)
                    # 处理日文季号转换（如"參之章"中的"參"）
                if "season_jp" in match_data and match_data["season_jp"]:
                    jp_val = match_data["season_jp"]
                    digit = self._chinese_to_digit(jp_val)
                    if digit:
                        match_data["season"] = str(digit)

                # 补全元数据
                for key, value in match_data.items():
                    if (
                        value
                        and key not in ("season_cn", "season_jp")
                        and not metadata.get(key)
                    ):
                        # 清理show_name：移除末尾点号，将点和连字符替换为空格，并首字母大写（用于日文/英文剧名）
                        if key == "show_name":
                            value = (
                                value.rstrip(".")
                                .replace(".", " ")
                                .replace("-", " ")
                                .title()
                            )
                            # 移除首尾多余空格
                            value = value.strip()
                            # 合并多余空格
                            value = re.sub(r"\s+", " ", value)
                            # 剥离残留技术词/版本词：
                            # "在这世界(更多一些)的角落 Extended 10bit QuickIO"
                            # 的 Extended(版本)/10bit(位深)/QuickIO(发布组) 是
                            # quality 已提取但 pattern 捕获时仍残留在标题里的词。
                            # ⚙ 只剥**确定的**版本/技术词，绝不「尾部任意英文
                            # 单词一刀切」：旧实现 `[A-Za-z]{2,10}$` 会把真实
                            # 副标题剥掉——线上案例
                            # ``第六感： B side - S01E01 - 第 1 集.mp4`` 的
                            # ``Side`` 被剥成 ``第六感: B``，随后又有中文主名化
                            # 把 `` B`` 剥成 ``第六感``，TMDB 便命中 2020 年的
                            # 《第六感》(108877) 而不是 《第六感: B side》(334553)。
                            # 已知发布组残渣（QuickIO/Dancho 等）由 _TECH_RESIDUE_RE
                            # 在 show_name 统一清洗阶段处理，无需在此一刀切。
                            if re.search(r"[\u4e00-\u9fff]", value):
                                while True:
                                    _nv = re.sub(
                                        r"\s+(?:extended|uncut|uncensored|unrated|"
                                        r"remastered|remaster|proper|repack|"
                                        r"internal|limited|theatrical|imax|"
                                        r"complete|director'?s\s*cut|"
                                        r"10bit|8bit|12bit|hdr|sdr)$",
                                        "",
                                        value,
                                        flags=re.IGNORECASE,
                                    )
                                    if _nv == value:
                                        break
                                    value = _nv
                        metadata[key] = value
                match_found = True

        # 提取字幕组信息（通常在文件名开头，格式为[字幕组名称]）
        # 在所有其他正则匹配之后提取，确保不会被覆盖
        # 但要排除已被识别为标题的中文方括号内容（如 [我是卧底].I'm.Undercover.2026...）
        release_group_pattern = r"^\[([^\]]+)\]"
        release_group_match = re.search(release_group_pattern, base_name)
        if release_group_match:
            potential_group = release_group_match.group(1)
            # 如果方括号内容是纯中文，且已经被识别为 show_name，则不当作发布组
            is_chinese_only = bool(re.match(r"^[\u4e00-\u9fff]+$", potential_group))
            if is_chinese_only and metadata.get("show_name") == potential_group:
                pass  # 这是标题，不是发布组
            else:
                metadata["release_group"] = potential_group

        # 提取末尾的发布组格式（如 -MagicStar 或 _HHWEB_mp4.strm）
        release_group_trailing_pattern = r"(?:[\-_])([A-Za-z]+)(?:\.(?:mkv|mp4|avi|flv|mov|wmv|strm)$|_(?:mkv|mp4|avi|flv|mov|wmv)\.strm$)"
        release_group_trailing_match = re.search(
            release_group_trailing_pattern, base_name
        )
        if release_group_trailing_match and not metadata.get("release_group"):
            metadata["release_group"] = release_group_trailing_match.group(1)

        # 提取不带方括号的发布组格式（如 AHTV.Judge.of.Song.Dynasty...）
        # 匹配连续大写字母组后跟点号或空格
        release_group_no_bracket_pattern = r"^([A-Z]{2,6})[._]"
        release_group_no_bracket_match = re.search(
            release_group_no_bracket_pattern, base_name
        )
        if release_group_no_bracket_match and not metadata.get("release_group"):
            # 只在方括号格式未匹配时才使用这种格式
            potential_group = release_group_no_bracket_match.group(1)
            # 排除纯TV/MOVIE等关键词
            if potential_group.lower() not in [
                "tv",
                "movie",
                "film",
                "bluray",
                "web",
                "hd",
                "dts",
                "aac",
            ]:
                metadata["release_group"] = potential_group

        # 先移除此处的媒体类型相关代码，将在后面统一处理

        if match_found:
            # Clean up show name
            if "show_name" in metadata:
                # 1. 优先处理罗马数字转换
                if "roman_season" in metadata and metadata["roman_season"]:
                    # 如果 season 和 episode 已通过 SxxExx 模式正确提取，跳过罗马数字处理
                    if metadata.get("season") and metadata.get("episode"):
                        pass
                    else:
                        digit = self._roman_to_digit(metadata["roman_season"])
                        if digit:
                            metadata["season"] = str(digit)
                            # 从剧名中剔除罗马数字后缀
                            metadata["show_name"] = re.sub(
                                rf"\s*{metadata['roman_season']}\s*$",
                                "",
                                metadata["show_name"],
                            ).strip()

                # 接下来执行常规清理
                show_name = metadata["show_name"]

                # 1.0 清理季号相关文本（如 "2nd Season", "-S2", "S2", "Season X" 等）
                if metadata.get("season"):
                    season_num = metadata["season"]
                    # 移除模式：数字+序数词+Season（如 "2nd Season"）
                    show_name = re.sub(
                        rf"\s*\b\d{{1,2}}(?:st|nd|rd|th)\s+Season",
                        "",
                        show_name,
                        flags=re.IGNORECASE,
                    )
                    # 移除模式：Season+数字（如 "Season 2"）
                    show_name = re.sub(
                        rf"\s*\bSeason\s+{season_num}\b",
                        "",
                        show_name,
                        flags=re.IGNORECASE,
                    )
                    # 移除模式：-S+数字 或 -S+数字+Season（如 "-S2" 或 "-S2 Season"）
                    show_name = re.sub(
                        rf"\s*-\s*[Ss]{season_num}(?:\s+Season)?",
                        "",
                        show_name,
                        flags=re.IGNORECASE,
                    )
                    # 移除模式：S+数字（如 "S2"）
                    show_name = re.sub(
                        rf"\s*\b[Ss]{season_num}\b",
                        "",
                        show_name,
                        flags=re.IGNORECASE,
                    )
                    # 移除模式：数字+季度/季（中文/日文）
                    show_name = re.sub(
                        rf"\s*\b\d{{1,2}}\s*(?:季度|季|シーズン)",
                        "",
                        show_name,
                        flags=re.IGNORECASE,
                    )
                    show_name = show_name.strip()

                # 1. 移除首部的发布组方括号，如 [Dynamis One]
                show_name = re.sub(r"^\[[^\]]+\]\s*", "", show_name)
                # 1.1 移除中文方括号并保留内容（如 【我推的孩子】 -> 我推的孩子）
                show_name = re.sub(r"【([^】]+)】", r"\1", show_name)
                # 1.5 移除括号内的纯语言标签 (JP)、(CN) 等
                language_tags_in_brackets = r"\s*\((JP|CN|CHS|JAP|ENG|CHT|SC|TC)\)\s*"
                show_name = re.sub(
                    language_tags_in_brackets, " ", show_name, flags=re.IGNORECASE
                )
                # 2. 移除首部的无括号发布组格式（如 AHTV.Judge, AHTV Judge, VCB-Studio）
                # 修复：添加已知发布组白名单检查，避免误判剧名中的大写字母缩写（如 MF GHOST 中的 MF）
                known_release_groups = [
                    "AHTV",
                    "VCB",
                    "GM",
                    "KTXP",
                    "NC",
                    "ANK",
                    "EMR",
                    "MISO",
                    "UHA",
                    "NPU",
                    "WOLF",
                    "SDMN",
                    "WMSUB",
                    "FLSNOW",
                    "ORION",
                    "KODAW",
                    "LEOPARD",
                    "IRIZA",
                    "KISS",
                    "MCE",
                    "MT",
                    "DHT",
                    "YTS",
                    "BONE",
                    "FZSD",
                    "SWEET",
                    "AOF",
                    "A-F",
                    "XKS",
                    "XKSUB",
                    "ZYZ",
                    "ZY",
                    "QY",
                    "KLM",
                    "KL",
                    "JZY",
                    "JZ",
                    "MNC",
                    "MN",
                    "MNG",
                    "HL",
                    "HAOLIN",
                    "FL",
                    "FLSNOW",
                    "MS",
                    "MOE",
                    "AGL",
                    "AG",
                    "DDL",
                    "DD",
                    "LUM",
                    "LUMINOUS",
                    "KLD",
                    "KALEIDO",
                    "OCT",
                    "OCTOPUS",
                    "JH",
                    "JUHUA",
                    "XM",
                    "XINGMENG",
                    "BY",
                    "BAIYU",
                    "TD",
                    "TIANDAO",
                    "QG",
                    "QINGGUO",
                    "YY",
                    "YIYU",
                    "XP",
                    "XIAOP",
                    "CX",
                    "CHUXUE",
                    "XX",
                    "XIAOXING",
                    "WZ",
                    "WANZI",
                    "XCX",
                    "XIAOCHENGXU",
                    "CY",
                    "CHUYIN",
                    "XXS",
                    "XIAOXING",
                    "QX",
                    "QIANXIA",
                    "MY",
                    "MENGYUE",
                    "RZ",
                    "ROUZONG",
                    "XK",
                    "XINGKONG",
                    "LY",
                    "LEYUAN",
                    "ZS",
                    "ZHONGSHEN",
                    "KAMIGAMI",
                    "QY",
                    "QIANYU",
                    "ML",
                    "MENGLAN",
                    "FZ",
                    "FENGZHIS",
                    "HM",
                    "HAOLIN",
                    "MS",
                    "MOSEN",
                    "AGL",
                    "AIGULU",
                    "DD",
                    "DIDI",
                    "LUM",
                    "LUMINOUS",
                    "KLD",
                    "KALEIDO",
                    "OCT",
                    "OCTOPUS",
                    "JH",
                    "JUHUA",
                    "XM",
                    "XINGMENG",
                    "BY",
                    "BAIYU",
                    "TD",
                    "TIANDAO",
                    "QG",
                    "QINGGUO",
                    "YY",
                    "YIYU",
                    "XP",
                    "XIAOP",
                    "CX",
                    "CHUXUE",
                    "XX",
                    "XIAOXING",
                    "WZ",
                    "WANZI",
                    "XCX",
                    "XIAOCHENGXU",
                    "CY",
                    "CHUYIN",
                    "XXS",
                    "XIAOXING",
                    "QX",
                    "QIANXIA",
                    "MY",
                    "MENGYUE",
                    "RZ",
                    "ROUZONG",
                    "XK",
                    "XINGKONG",
                    "LY",
                    "LEYUAN",
                    "ZS",
                    "ZHONGSHEN",
                    "KAMIGAMI",
                    "QY",
                    "QIANYU",
                    "ML",
                    "MENGLAN",
                    "FZ",
                    "FENGZHIS",
                ]

                # 只有当匹配的大写字母在已知发布组列表中时才移除
                def remove_release_group(match):
                    group_name = match.group(1)
                    if group_name in known_release_groups:
                        return ""
                    return match.group(0)  # 保留原始内容

                show_name = re.sub(
                    r"^([A-Z]{2,6})(?:[._]|\s)\s*", remove_release_group, show_name
                )
                # 2.5 移除括号内的年份 (2022) - 无论位置如何
                show_name = re.sub(r"\s*\(\d{4}(?:-\d{4})?\)\s*", " ", show_name)
                # 2.5 移除包含质量标记的圆括号内容（如 (1080p NF WEB-DL x265 10bit Silence)）
                quality_keywords = r"1080p|720p|480p|360p|2160p|4k|uhd|fhd|bluray|bdrip|web-dl|webrip|dvdrip|bd|dvd|web|x264|x265|h264|h265|hevc|dts|ac3|ddp|aac|dts-hd|truehd|atmos|flac|repack|proper|internal|5\.1|7\.1|10bit|NF|Netflix|Disney\+|HBO|Amazon|Prime|Apple\+"
                show_name = re.sub(
                    r"\s*\([^)]*(" + quality_keywords + r")[^)]*\)",
                    "",
                    show_name,
                    flags=re.IGNORECASE,
                )
                # 3. 移除方括号内的标签，如 [国漫]、[中文配音] 等
                # 先移除特定的常见标签
                common_tags = [
                    "国漫",
                    "日漫",
                    "美漫",
                    "新番",
                    "GM-Team",
                    "Team",
                    "Group",
                    "Raws",
                    "Studio",
                    "中文配音",
                    "中配",
                    "配音",
                    "繁中",
                    "简中",
                    "CHT",
                    "CHS",
                    "AHTV",
                    "CCTV",
                    "BTV",
                    "HunanTV",
                    "JSTV",
                    "ZJTV",
                ]
                for tag in common_tags:
                    show_name = re.sub(
                        r"\[\s*" + re.escape(tag) + r"\s*\]",
                        "",
                        show_name,
                        flags=re.IGNORECASE,
                    )
                # 4. 移除剩余的所有方括号内容（用于搜索时更干净）
                show_name = re.sub(r"\[[^\]]+\]", "", show_name)

                # 5. 移除常见的语言标签
                language_tags = [
                    "CHINESE",
                    "ENGLISH",
                    "JAPANESE",
                    "KOREAN",
                    "中文",
                    "英语",
                    "日语",
                    "韩语",
                    "中字",
                    "英字",
                    "双语",
                ]
                for tag in language_tags:
                    show_name = re.sub(
                        r"\s+" + re.escape(tag) + r"\s*$",
                        "",
                        show_name,
                        flags=re.IGNORECASE,
                    )
                    show_name = re.sub(
                        r"^\s*" + re.escape(tag) + r"\s+",
                        "",
                        show_name,
                        flags=re.IGNORECASE,
                    )
                    show_name = re.sub(
                        r"\s+" + re.escape(tag) + r"\s+",
                        " ",
                        show_name,
                        flags=re.IGNORECASE,
                    )

                # 5.5 如果没有提取到季号，但show_name末尾有_数字格式，提取为季号
                # 如 Baka_Test_Shoukanjuu_2 -> 季号2，同时从show_name中移除
                if not metadata.get("season"):
                    underscore_season_match = re.search(r"_(\d{1,2})\s*$", show_name)
                    if underscore_season_match:
                        season_num = int(underscore_season_match.group(1))
                        # 排除年份（如 _2024）和过大的数字（如 _1080）
                        if season_num <= 20:
                            metadata["season"] = str(season_num)
                            show_name = show_name[
                                : underscore_season_match.start()
                            ].strip()

                # 6. 额外清理：如果剧名末尾残存了连集信息（如 Pocket Monsters 115），剔除它；
                # 但已提取到季/集号时不剥——"Steins;Gate 0 [02]" 的 " 0" 是标题续作
                # 编号（Steins;Gate 0），不是季号；keep_trailing_number（父目录名提取）
                # 时也不剥——"命运石之门 0" 目录的 " 0" 是标题一部分
                if (
                    (not keep_trailing_number)
                    and not metadata.get("season")
                    and not metadata.get("episode")
                ):
                    show_name = re.sub(r"\s+\d+(?:-\d+)?$", "", show_name)

                # 7. 移除周年纪念/特别篇标记（如 _30th_1hSP, _25th_Anniversary 等）
                show_name = re.sub(
                    r"_\d+(?:th|nd|rd|st)?(?:_?\d+h(?:SP)?)?\s*$",
                    "",
                    show_name,
                    flags=re.IGNORECASE,
                )
                # 5.6 提取文本型季号（如 2nd Season, Season 2, S2 等）
                if not metadata.get("season"):
                    # 尝试匹配: Show Name 2nd Season, Show Name Season 2, Show Name - S2, Show Name 2
                    patterns = [
                        r"(?:\s+|^)(?P<num>\d{1,2})(?:st|nd|rd|th)\s+Season.*$",  # 2nd Season (with trailing)
                        r"(?:\s+|^)Season\s+(?P<num>\d{1,2}).*$",  # Season 2 (with trailing)
                        r"(?:\s+|^)S(?P<num>\d{1,2})(?:\s+Season)?.*$",  # S2 或 S2 Season
                        r"(?:\s+|^)(?P<num>\d{1,2})(?:\s+シーズン|\s+季度).*$",  # 日语/中文
                    ]
                    for pat in patterns:
                        m = re.search(pat, show_name, re.IGNORECASE)
                        if m:
                            season_num = int(m.group("num"))
                            if 1 <= season_num <= 30:
                                metadata["season"] = str(season_num)
                                # 移除整个匹配的后缀
                                show_name = re.sub(
                                    pat, "", show_name, flags=re.IGNORECASE
                                ).strip()
                                break

                logger.info(f"[DBG-SN3] 写回1: {show_name!r}")
                metadata["show_name"] = show_name.strip()
                show_name = show_name.strip().rstrip(".-")
                # 移除多余的空格（包含双空格）
                show_name = re.sub(r"\s+", " ", show_name)

                # 特别处理中文名称，不进行title()转换
                if re.search(r"[\u4e00-\u9fff]", show_name):
                    # 只替换英文点(.)，保留中文点(·)
                    show_name = re.sub(r"\.", " ", show_name).strip()
                    # 移除副标题（只移除明确的副标题关键词，保留正式剧名部分）
                    # 使用与 _clean_filename_for_search 相同的逻辑
                    if "·" in show_name:
                        subtitle_keywords = [
                            r"篇",
                            r"章",
                            r"回",
                            r"卷",
                            r"部",
                            r"季",
                            r"传",
                            r"特别篇",
                            r"番外篇",
                            r"外传",
                            r"前传",
                            r"后传",
                        ]
                        subtitle_pattern = (
                            r"·.*?(?:"
                            + "|".join(subtitle_keywords)
                            + r")(?=$|\s|\.|\-|\(|\[|，|、)"
                        )
                        show_name = re.sub(subtitle_pattern, "", show_name)
                else:
                    show_name = re.sub(r"\.", " ", show_name).title().strip()

        # 专门处理EPxx格式：如果有episode信息，直接从原始文件名提取show_name
        if metadata.get("episode") and re.search(
            r"(?i)[.\s]EP\d+[.\s]", metadata.get("original_filename", "")
        ):
            episode_str = metadata["episode"]
            filename_parts = metadata["original_filename"].split(".")
            new_show_name = []
            found_ep = False

            for part in filename_parts:
                # 检查是否包含EPxx模式
                if re.search(r"(?i)EP" + re.escape(episode_str) + r"[a-zA-Z]*", part):
                    found_ep = True
                    break
                new_show_name.append(part)

            if found_ep and new_show_name:
                # 重新组合show_name
                show_name = ".".join(new_show_name)
                # 移除可能的字幕组标记（如[xxx]）
                show_name = re.sub(r"^\[[^\]]+\]\s*", "", show_name)
                # 处理点分隔的情况
                if "." in show_name:
                    # 对于包含中文的名称，直接替换点为空格
                    if re.search(r"[\u4e00-\u9fff]", show_name):
                        show_name = show_name.replace(".", " ").strip()
                    # 对于英文名称，替换点为空格并转为title格式
                    else:
                        show_name = show_name.replace(".", " ").title().strip()

                metadata["show_name"] = show_name.strip()

        # ⚙ 中文剧名.数字 = 集号（"遮天.186.4K.mkv" / "狂飙.01.开端.2023" /
        # "火影忍者.115[www.xxx].mkv"）：国产剧/国漫常用「中文剧名.集号」点分
        # 命名，但 cleaned_name 会把点分数字当噪音剥掉（下方正则链匹配不到），
        # 必须在 cleaned_name 解析之前基于原始文件名提取。安全约束：
        #   * 1 位数字不提取——电影系列续集号（"复仇者联盟.2.2015.1080p" 的 2）
        #   * 4 位年份形状不提取（"让子弹飞.2010.1080p" 的 2010）；年份范围外
        #     的 4 位数仍是集号（"海贼王.1045.4K" 的 1045）
        #   * 数字后跟 p/P/k/K（分辨率）不提取（"特工迷阵.1080p.HD中英双字"）
        m_cn_num = re.match(
            r"^(?P<show_name>[\u4e00-\u9fff]{2,})\.(?P<episode>\d{2,10})(?![0-9pPkK])",
            base_name,
        )
        if m_cn_num:
            _cn_show = m_cn_num.group("show_name")
            _cn_ep_raw = m_cn_num.group("episode")
            _cn_ep = int(_cn_ep_raw)
            # 4 位且处于常见年份范围（1850-2035）→ 是年份，不提取
            # （"让子弹飞.2010.1080p" 的 2010）；范围外（"海贼王.1045.4K"
            # 的 1045）仍是集号
            _is_year_shape = len(_cn_ep_raw) == 4 and 1850 <= _cn_ep <= 2035
            # 与 is_tv 校验一致：集号超过 1000 视为误识别
            if not _is_year_shape and _cn_ep <= 1000:
                metadata["show_name"] = _cn_show
                metadata["episode"] = str(_cn_ep)
                match_found = True
                logger.debug(f"中文剧名.数字提取集号: '{_cn_show}' episode={_cn_ep}")

        # 如果直接从原始文件名中没有匹配到，再尝试从清理后的文件名中匹配
        if not match_found:
            # 电影上下文：带年份且无剧集标记（或完整电影技术链）时，
            # cleaned_name 二次遍历提取的 episode 可能是续集号/音轨数/年份
            # （"Spider Man 3 2007 4K..." 的 3 / "DDP 5 1-MAX" 的 5 /
            # "MA5 1 TriAudio" 的 1），不可信，只采纳 show_name
            movie_context = bool(
                metadata.get("year")
                and not re.search(
                    r"(?i)(\bS\d{1,2}E\d+(?:\b|[^a-zA-Z])|第\d+[集话季話]|EP\d+|(?:^|[.\s])E\d{1,4}(?=[.\s\-\[\(\)]|$)|\d+[话話]|(?<![A-Za-z])\s*-(?!\d{1,2}[a-zA-Z])(?!\d{3,4}[pPkK])\d{1,3}(?!\d{4})(?!\.\d))",
                    base_name,
                )
            )
            for pattern in patterns:
                match = re.search(pattern, cleaned_name, re.IGNORECASE)
                if match:
                    match_data_2 = match.groupdict()
                    # 4 位年份数字（19xx/20xx）不当集号："1917 4K.mkv" 的 1917
                    # 是电影年份名（无括号年份时 movie_context 不生效，这里兜底）
                    if match_data_2.get("episode") and re.match(
                        r"^(?:19|20)\d{2}$", str(match_data_2["episode"])
                    ):
                        match_data_2.pop("episode", None)
                    if movie_context:
                        # 只采纳 show_name，丢弃续集号/音轨/年份被误当的 episode/season
                        for key in ("episode", "season", "season_cn", "season_jp"):
                            match_data_2.pop(key, None)
                    # Clean up show name
                    if "show_name" in metadata:
                        # 移除show_name中的年份信息
                        show_name = metadata["show_name"]
                        # 移除括号内的年份 (2022) - 无论位置如何
                        show_name = re.sub(
                            r"\s*\(\d{4}(?:-\d{4})?\)\s*", " ", show_name
                        )
                        # 移除包含质量标记的圆括号内容（如 (1080p NF WEB-DL x265 10bit Silence)）
                        quality_keywords = r"1080p|720p|480p|360p|2160p|4k|uhd|fhd|bluray|bdrip|web-dl|webrip|dvdrip|bd|dvd|web|x264|x265|h264|h265|hevc|dts|ac3|ddp|aac|dts-hd|truehd|atmos|flac|repack|proper|internal|5\.1|7\.1|10bit|NF|Netflix|Disney\+|HBO|Amazon|Prime|Apple\+"
                        show_name = re.sub(
                            r"\s*\([^)]*(" + quality_keywords + r")[^)]*\)",
                            "",
                            show_name,
                            flags=re.IGNORECASE,
                        )
                        # 移除末尾的空格和点
                        show_name = show_name.strip().rstrip(".-")
                        # 移除多余的空格
                        show_name = re.sub(r"\s+", " ", show_name)

                        # 特别处理中文名称，不进行title()转换
                        if re.search(r"[\u4e00-\u9fff]", show_name):
                            show_name = show_name.replace(".", " ").strip()
                        else:
                            show_name = show_name.replace(".", " ").title().strip()

                        # 移除show_name中EPxx及之后的部分（处理点分隔文件名）
                        ep_match = re.search(r"(?i)\s+EP\d+\s*", show_name)
                        if ep_match:
                            show_name = show_name[: ep_match.start()].strip()

                        metadata["show_name"] = show_name
                    break

        # 如果没有匹配到show_name但有cleaned_name，尝试提取show_name
        if not metadata.get("show_name") and cleaned_name:
            # 从清理后的名称中提取可能的剧集信息，然后获取show_name
            season_episode_pattern = r"(S\d+E\d+|第\d+季第\d+集。第\d+集)"
            match = re.search(season_episode_pattern, cleaned_name, re.IGNORECASE)
            if match:
                # 提取show_name为剧集信息前的部分
                show_name = cleaned_name[: match.start()].strip()
                if show_name:
                    metadata["show_name"] = show_name

        # LLM 兜底识别逻辑已移至 extract_metadata 方法中
        # 在父目录补全之后、TMDB查询之前触发
        # 这里不再触发 LLM 兜底，避免跳过父目录补全逻辑

        # 媒体类型检测逻辑改进：
        # 1. 优先检测明显的剧集格式
        is_tv = False

        # 检查是否有明确的SxxExx格式（即使包含PT/网盘标签）
        # SxxExx格式是最明确的剧集标识，应该优先识别
        if re.search(r"(?i)(^|[^a-zA-Z])S\d+E\d+($|[^a-zA-Z])", base_name):
            is_tv = True
        # 检查其他季集信息，包括中文季集格式和OVA/SP标识，即使包含分辨率等信息
        # 只要有明确的季集标识就应识别为TV，避免将包含分辨率的中文剧集或OVA/SP误判为电影
        elif re.search(
            r"(?i)(^|[^a-zA-Z])(第\d+季|第\d+[集话話]|EP\d+|\d+[话話]|OVA\d+|SP\d+)",
            base_name,
        ):
            is_tv = True
        # 检查独立 E## 剧集标记（如 .E01.、.E32.、 E32 等），E 前面必须是分隔符
        elif re.search(
            r"(?i)(^|[.\s])E(?P<episode>\d{1,4})(?=[.\s\-\[\(\)]|$)", base_name
        ):
            is_tv = True
        # 检查 "- 集号" 格式（如 "Show Name - 19"）
        # 避免将年份误识别为集号（如 "Show Name 2025 - 19" 中，2025是年份，19是集号）
        elif re.search(
            r"(?i)^\[?[^\]]*\]?\s*[^\-]+\s+-\s+\d{1,3}(?!\d{4})(?:\s|\[|\(|$)",
            base_name,
        ):
            is_tv = True
        elif metadata.get("season") and metadata.get("episode"):
            # 检查season和episode是否合理（避免将年份等数字误识别）
            try:
                season_num = int(metadata["season"])
                episode_num = int(metadata["episode"])
                # 如果season大于10或episode大于1000，可能是误识别
                if season_num > 10 or episode_num > 1000:
                    is_tv = False
                else:
                    # 进一步检查：如果集号等于年份，很可能是误识别
                    if metadata.get("year") and str(episode_num) == metadata.get(
                        "year"
                    ):
                        is_tv = False
                    # 进一步检查：如果季号等于年份，很可能是误识别
                    elif metadata.get("year") and str(season_num) == metadata.get(
                        "year"
                    ):
                        is_tv = False
                    else:
                        is_tv = True
            except (ValueError, TypeError):
                is_tv = False

        # 统一检查：如果已经识别为TV，需要验证season和episode是否合理
        if is_tv:
            if metadata.get("season") and metadata.get("episode"):
                try:
                    season_num = int(metadata["season"])
                    episode_num = int(metadata["episode"])
                    # 如果episode大于1000，可能是误识别
                    if episode_num > 1000:
                        is_tv = False
                    # 如果season大于10
                    elif season_num > 10:
                        # 进一步检查：如果季号等于年份，很可能是误识别
                        if metadata.get("year") and str(season_num) == metadata.get(
                            "year"
                        ):
                            # 清空被误识别的season，但保持is_tv=True因为episode仍然有效
                            metadata["season"] = None
                        else:
                            # 季号大于10但不等于年份，可能是多季剧集，不清空
                            pass
                    # 进一步检查：如果集号等于年份，很可能是误识别
                    elif metadata.get("year") and str(episode_num) == metadata.get(
                        "year"
                    ):
                        is_tv = False
                except (ValueError, TypeError):
                    is_tv = False
            elif metadata.get("season"):
                try:
                    season_num = int(metadata["season"])
                    # 如果season大于10，可能是误识别
                    if season_num > 10:
                        # 进一步检查：如果季号等于年份，很可能是误识别
                        if metadata.get("year") and str(season_num) == metadata.get(
                            "year"
                        ):
                            # 清空被误识别的season，但保持is_tv=True因为episode可能仍然有效
                            metadata["season"] = None
                        else:
                            # 季号大于10但不等于年份，可能是多季剧集，不清空
                            pass
                except (ValueError, TypeError):
                    is_tv = False
        elif metadata.get("season") or metadata.get("episode"):
            # 只有season或只有episode的情况
            try:
                if metadata.get("season"):
                    season_num = int(metadata["season"])
                    if season_num > 10:
                        is_tv = False
                    else:
                        # 进一步检查：如果季号等于年份，很可能是误识别
                        if metadata.get("year") and str(season_num) == metadata.get(
                            "year"
                        ):
                            is_tv = False
                        else:
                            is_tv = True
                if metadata.get("episode"):
                    episode_num = int(metadata["episode"])
                    if episode_num > 1000:
                        is_tv = False
                    else:
                        # 进一步检查：如果集号等于年份，很可能是误识别
                        if metadata.get("year") and str(episode_num) == metadata.get(
                            "year"
                        ):
                            is_tv = False
                        else:
                            is_tv = True
            except (ValueError, TypeError):
                is_tv = False

        # 2. 检测电影类型
        is_movie = False
        # 优先检测PT/网盘常见的电影命名格式（包含分辨率、编码、来源等信息）
        # 但如果已经识别为TV（有明确的季集信息），则不再识别为电影
        if not is_tv and re.search(
            r"(?i)(2160p|4k|uhd|fhd|1080p|720p|480p|360p|240p)(?:\.|\s)(web-dl|bluray|bdrip|hdrip|dvdrip|webdl|bd|dvd)(?:\.|\s)(x264|x265|h264|h265|hevc|xvid|divx)",
            base_name,
        ):
            is_movie = True
        elif re.search(
            r"\bMovie\b|\bmovie\b|\bFilm\b|\bfilm\b", base_name, re.IGNORECASE
        ):
            is_movie = True
        elif metadata.get("year"):
            # 如果season或episode等于年份，很可能是电影
            if metadata.get("season") == metadata.get("year") or metadata.get(
                "episode"
            ) == metadata.get("year"):
                is_movie = True
            # 如果文件名中包含年份，且没有明确的剧集格式，需要进一步判断
            # 不要立即默认为电影，而是标记为不确定，让TMDB查询来决定
            elif not re.search(
                r"(?i)(^|[^a-zA-Z])S\d+E\d+($|[^a-zA-Z])|第\d+季|第\d+集|EP\d+|(^|[.\s])E\d{1,4}(?=[.\s\-\[\(\)]|$)",
                base_name,
            ):
                # 有年份但无集信息，暂时不确定类型，设置为None让后续TMDB查询决定
                is_movie = None  # 不确定
        # 3. 如果文件名看起来像电影格式（包含分辨率、编码等信息），判定为电影
        elif re.search(
            r"(?i)(2160p|4k|uhd|fhd|1080p|720p|480p|360p|240p)\s*(?:\[|\()?\d{4}(?:\]|\))?",
            base_name,
        ):
            is_movie = True

        # 3. 确定最终媒体类型
        # 优先考虑明确的剧集格式，即使同时满足电影格式也应识别为TV
        if is_tv:
            metadata["media_type"] = "tv"
        elif is_movie is True:
            metadata["media_type"] = "movie"
        elif is_movie is None:
            # 不确定类型，设置为None，让TMDB查询决定
            metadata["media_type"] = None
        else:
            # 默认情况，根据是否有季集信息判断
            if metadata.get("season") or metadata.get("episode"):
                metadata["media_type"] = "tv"
            else:
                # 纯数字文件名（"01.mp4"/"222 4k.mp4"/"03 1080p.mkv"）是
                # 剧集集号形态（裸集号场景 L2 路径上下文已识别 episode，但 regex
                # 层看不到父目录），不应默认 movie——否则 resolver 单 regex 来源
                # 会把真实剧集锁死成 movie（如 "完美世界\\222 4k.mp4" 的 222
                # 集）；先剥质量标签（"222 4k" -> "222"）再判定；4 位年份数字
                # （1917）才是电影
                _stem = Path(str(metadata.get("original_filename", ""))).stem
                _stem_clean = re.sub(
                    r"(?i)[\s._-]*(?:2160p|4k|uhd|fhd|1080p|720p|480p|360p|240p)"
                    r"[\s._-]*",
                    "",
                    _stem,
                ).strip()
                if _stem_clean and re.fullmatch(r"\d{1,3}", _stem_clean):
                    metadata["media_type"] = "tv"
                else:
                    metadata["media_type"] = "movie"

        # 根据媒体类型处理season和episode的默认值
        media_type = metadata.get("media_type")
        if media_type == "tv":
            # 对于电视剧，如果有明确的episode但没有season，默认设置season=1
            # 无论是否有显式的季号标识（Sxx或第x季），只要是TV类型且有集号，就应该有季号
            if metadata.get("episode") and not metadata.get("season"):
                metadata["season"] = "1"
        else:  # movie类型
            # 对于电影，清空season和episode
            metadata["season"] = None
            metadata["episode"] = None

        # 额外的安全检查：如果是电影，确保没有season和episode
        if metadata.get("media_type") == "movie":
            metadata["season"] = None
            metadata["episode"] = None

        # 统一清理show_name：处理点分隔的文件名
        if metadata.get("show_name") and metadata.get("episode"):
            # 直接使用original_filename处理，确保能正确提取（只取文件名部分）
            filename_only = Path(metadata["original_filename"]).name
            filename_parts = filename_only.split(".")
            episode_str = metadata.get("episode")
            new_parts = []
            found_ep = False

            for part in filename_parts:
                # 检查是否包含EPxx模式
                if re.search(r"(?i)EP" + re.escape(episode_str) + r"[a-zA-Z]*", part):
                    found_ep = True
                    break
                new_parts.append(part)

            if found_ep and new_parts:
                # 重新组合show_name
                show_name = ".".join(new_parts)
                # 移除可能的字幕组标记（如[xxx]）
                show_name = re.sub(r"^\[[^\]]+\]\s*", "", show_name)
                # 对于英文名称，替换点为空格并转为title格式
                if not re.search(r"[\u4e00-\u9fff]", show_name):
                    show_name = show_name.replace(".", " ").title().strip()
                else:
                    show_name = show_name.replace(".", " ").strip()
                metadata["show_name"] = show_name

            show_name = metadata["show_name"]

            # 0. 剥离版本后缀（Extended Edition / Unrated / Theatrical Edition /
            # Director's Cut / Special Edition 等）："少年汉尼拔 - Unrated" 的
            # "- Unrated" 不是剧名一部分，残留会污染搜索词导致识别失败
            show_name = re.sub(
                r"\s*-\s*(?:Extended|Unrated|Theatrical|Director'?s|Special|"
                r"Ultimate|Collector'?s|Restored)\s+"
                r"(?:Edition|Cut)\s*$",
                "",
                show_name,
                flags=re.IGNORECASE,
            )
            show_name = re.sub(
                r"\s*-\s*(?:Unrated|Extended)\s*$",
                "",
                show_name,
                flags=re.IGNORECASE,
            )

            # 1. 移除括号内的年份和其他信息
            # 例如：(2022), [2023], (2021-2024) 等
            show_name = re.sub(r"\s*[\[\(]\d{4}(?:-\d{4})?[\]\)]\s*", " ", show_name)

            # 2. 移除独立的年份数字
            show_name = re.sub(r"\s+\d{4}\s*$", "", show_name)

            # 3. 处理点号分隔的情况
            # 例如：瑞草洞.Law.and.the.City.2025 -> 瑞草洞
            # 但保留类似"假面骑士.ZEZTZ"中的系列标识
            if (
                "." in show_name
                and re.search(r"[\u4e00-\u9fff]", show_name)
                and metadata.get("media_type") != "movie"
            ):
                parts = show_name.split(".")
                # 收集所有相关部分：包含中文的部分和可能的系列标识
                relevant_parts = []
                found_chinese = False
                for part in parts:
                    if re.search(r"[\u4e00-\u9fff]", part):
                        relevant_parts.append(part)
                        found_chinese = True
                    elif found_chinese and (
                        part.isupper() or re.match(r"^[A-Z0-9]{2,}$", part)
                    ):
                        # 如果已经找到了中文部分，并且下一个部分是大写字母组合（可能是系列标识），则保留
                        relevant_parts.append(part)
                    elif found_chinese:
                        # 否则停止收集
                        break
                if relevant_parts:
                    show_name = " ".join(relevant_parts)
            # 对于电影，不要截断英文名称，保留所有有意义的部分
            # 只移除明显的质量标签和年份信息
            elif "." in show_name and metadata.get("media_type") == "movie":
                # 保留所有点号分隔的部分，但移除年份和质量标签
                parts = show_name.split(".")
                filtered_parts = []
                quality_tags = [
                    "2160p",
                    "4k",
                    "uhd",
                    "fhd",
                    "1080p",
                    "720p",
                    "480p",
                    "360p",
                    "240p",
                    "web-dl",
                    "bluray",
                    "bdrip",
                    "hdrip",
                    "dvdrip",
                    "webdl",
                    "bd",
                    "dvd",
                    "x264",
                    "x265",
                    "h264",
                    "h265",
                    "hevc",
                    "xvid",
                    "divx",
                    "dts",
                    "ac3",
                    "dd5.1",
                    "aac",
                    "5.1",
                    "7.1",
                ]
                for part in parts:
                    # 跳过明显的年份和质量标签
                    if re.match(r"^\d{4}$", part) or part.lower() in quality_tags:
                        continue
                    filtered_parts.append(part)
                if filtered_parts:
                    show_name = " ".join(filtered_parts)
                else:
                    # 如果过滤后没有内容，保留原始show_name
                    show_name = metadata["show_name"]

            # 4. 处理空格分隔的副标题
            # 例如：瑞草洞 Law and the City -> 瑞草洞
            # 但保留类似"假面骑士 ZEZTZ"中的系列标识
            # 以及类似"人中之龍 Powered by 日本統一"这种中文夹英文的情况
            if " " in show_name and re.search(r"[\u4e00-\u9fff]", show_name):
                parts = show_name.split(" ")
                # 检查后面是否还有中文部分（用于处理"中文 英文 中文"的情况）
                has_chinese_after = False
                for i, part in enumerate(parts):
                    if re.search(r"[\u4e00-\u9fff]", part):
                        # 检查后面是否还有中文
                        for later_part in parts[i + 1 :]:
                            if re.search(r"[\u4e00-\u9fff]", later_part):
                                has_chinese_after = True
                                break
                        break

                if has_chinese_after:
                    # 如果后面还有中文，保留整个名称（如"人中之龍 Powered by 日本統一"）
                    pass
                elif _cn_part_ends_with_separator(parts):
                    # ⚙ 中文部分以分隔符结尾（"第六感: B side"）：后半段是有意
                    # 副标题，不是音译重复——整体保留。旧逻辑只留「中文 + 末尾
                    # 大写系列标识」，把 "B side" 的 "side" 丢掉（只剩
                    # "第六感: B"），后续又丢掉 " B" → "第六感"，TMDB 便
                    # 命中同名 2020 年综艺而不是《第六感: B side》(334553)
                    pass
                else:
                    # 否则只保留中文部分和可能的大写系列标识
                    relevant_parts = []
                    found_chinese = False
                    for part in parts:
                        if re.search(r"[\u4e00-\u9fff]", part):
                            relevant_parts.append(part)
                            found_chinese = True
                        elif found_chinese and (
                            part.isupper() or re.match(r"^[A-Z0-9]{2,}$", part)
                        ):
                            # 如果已经找到了中文部分，并且下一个部分是大写字母组合（可能是系列标识），则保留
                            relevant_parts.append(part)
                        elif found_chinese:
                            # 否则停止收集
                            break
                    if relevant_parts:
                        show_name = " ".join(relevant_parts)

                # 5. 移除常见的修饰词
                modifiers = [
                    r"\s+特别版\s*$",
                    r"\s+导演剪辑版\s*$",
                    r"\s+加长版\s*$",
                    r"\s+最终版\s*$",
                ]
                for modifier in modifiers:
                    show_name = re.sub(modifier, "", show_name, flags=re.IGNORECASE)

                # 6. 移除多余的空格和特殊字符（保留中文点(·)）
                show_name = show_name.strip().rstrip(".-")
                show_name = re.sub(r"\s+", " ", show_name)
                # 移除非字母数字和中文的字符（包括中文点(·)）
                show_name = re.sub(r"[^\w\s\u4e00-\u9fff·]", "", show_name)

                metadata["show_name"] = show_name
            else:
                # show_name 不包含空格和中文，或者是纯英文/纯下划线格式
                # 先检查 show_name 是否已经是有效的值
                # 如果是有效的剧名（非空、不是纯数字、长度合理），直接保存
                if show_name and (
                    not show_name.isdigit()
                    or (
                        show_name.isdigit()
                        and metadata.get("year")
                        and show_name != metadata.get("year")
                    )
                ):
                    # 清理下划线和多余空格
                    show_name = show_name.replace("_", " ").strip()
                    show_name = re.sub(r"\s+", " ", show_name)
                    metadata["show_name"] = show_name
                # 如果 show_name 无效，使用清理后的文件名作为默认值
                elif cleaned_name:
                    # 移除明显的年份和质量标签
                    default_show_name = cleaned_name
                    # 移除括号内的内容
                    default_show_name = re.sub(
                        r"[\[\(].*?[\]\)]", "", default_show_name
                    )
                    # 移除年份
                    default_show_name = re.sub(r"\s*\d{4}\s*", "", default_show_name)
                    # 移除多余的空格和特殊字符
                    default_show_name = default_show_name.strip().rstrip(".")
                    default_show_name = re.sub(r"\s+", " ", default_show_name)
                    default_show_name = re.sub(
                        r"[^\w\s\u4e00-\u9fff]", "", default_show_name
                    )
                    metadata["show_name"] = default_show_name
                # 最后的备用方案：使用文件名的基本部分
                else:
                    metadata["show_name"] = os.path.splitext(base_name)[0]

            # 最终清理：确保show_name没有多余空格和尾部残留
            if metadata.get("show_name"):
                show_name = metadata["show_name"]
                # 移除双空格
                show_name = re.sub(r"\s+", " ", show_name)
                # 移除尾部残留的质量标签和数字（如 px2645, 1 等）
                show_name = re.sub(
                    r"\s+[a-z]+\d+\s*$", "", show_name, flags=re.IGNORECASE
                )
                # 纯尾部数字同样只剥残留（如 "Pocket Monsters 115"）；
                # 已提取季/集号或 parent 模式（keep_trailing_number）时不剥——
                # "Steins;Gate 0" 的 " 0" 是标题续作编号
                if (
                    (not keep_trailing_number)
                    and not metadata.get("season")
                    and not metadata.get("episode")
                ):
                    show_name = re.sub(r"\s+\d+\s*$", "", show_name)
                show_name = show_name.strip()
                metadata["show_name"] = show_name

            # 罗马数字季号（日漫）："Clevatess Ⅱ－魔獸之王與虛假的勇者傳承－"
            # 的 Ⅱ = 第二季。必须在此 return 之前执行（match_found=True 时
            # 下面会提前 return，尾部代码不执行）
            self._apply_roman_numeral_season(metadata)

            logger.debug(
                f"_extract_with_regex: returning, metadata is None: {metadata is None}, keys: {list(metadata.keys()) if metadata else None}"
            )
            return metadata

        # 兜底：正则模式未匹配到 show_name 时，使用文件名（不含路径）作为 show_name
        # 仅当文件名包含中文字符时启用（中文极少是质量标签/技术信息，
        # 避免将 1080p.mkv、Toy.Story.4.2019.mp4 等误用为 show_name）
        if "show_name" not in metadata:
            basename = os.path.basename(base_name)
            file_stem = os.path.splitext(basename)[0]
            if file_stem and re.search(r"[\u4e00-\u9fff]", file_stem):
                show_name = file_stem.replace("_", " ").replace(".", " ").strip()
                show_name = re.sub(r"\s+", " ", show_name)
                # 移除质量标签/音轨/编码词（DTSHD-MA / TrueHD 等变体也用
                # 词边界匹配，避免 "突袭2:暴徒 (2014) 1080p DTSHD-MA" 残留
                # DTSHD/1080p 进搜索词）
                quality_pattern = r"\b(1080p|720p|480p|360p|2160p|4k|uhd|fhd|bluray|bdrip|web-dl|webrip|hdr|sdr|hevc|h264|h265|x264|x265|aac|eac3|ac3|dts|dts[\s-]?hd|dtshd|ddp|truehd|atmos|flac|opus|5\.1|7\.1|remux|extended|10bit|8bit|quickio|dancho|dee-c|aao)\b"
                show_name = re.sub(quality_pattern, "", show_name, flags=re.IGNORECASE)
                # 残余技术词/发布组（file_stem 兜底时 quality_pattern 未尽词，
                # 如 "...角落 Extended 10bit QuickIO" 的残留）连续剥离：
                # ⚙ 只剥**确定的**版本/技术词，不做「尾部任意英文单词一刀切」
                # （旧 `[A-Za-z]{2,10}$` 会把真实副标题剥掉：
                # ``第六感： B side (2026)/...`` 的 ``side`` → ``第六感: B``）。
                # 已知发布组残渣（QuickIO/Dancho 等）由 _TECH_RESIDUE_RE 清洗。
                while True:
                    _nv = re.sub(
                        r"\s+(?:extended|uncut|uncensored|unrated|"
                        r"remastered|remaster|proper|repack|internal|limited|"
                        r"theatrical|imax|complete|director'?s\s*cut|"
                        r"10bit|8bit|12bit|hdr|sdr)$",
                        "",
                        show_name,
                        flags=re.IGNORECASE,
                    )
                    if _nv == show_name:
                        break
                    show_name = _nv
                # 移除年份：先带括号整块移除（(2014) 不留空括号），再移除裸年份
                show_name = re.sub(
                    r"\s*[\[\(]\d{4}(?:-\d{4})?[\]\)]\s*", " ", show_name
                )
                show_name = re.sub(r"\s*\d{4}\s*", " ", show_name)
                # 清理可能的空括号残留（其他分支剥年份后留下的 ()）
                show_name = re.sub(r"[\[\(]\s*[\]\)]", " ", show_name)
                show_name = show_name.strip().rstrip(".-")
                show_name = re.sub(r"\s+", " ", show_name)
                if show_name:
                    metadata["show_name"] = show_name
                    logger.debug(
                        f"正则模式未匹配，使用中文文件名作为 show_name: {show_name}"
                    )

        # Ensure we always return a dict (fallback when show_name not in metadata)
        # 最后兜底：show_name 尾部版本后缀残留（"少年汉尼拔 - Unrated" 来自
        # 某些 pattern 的 show_name 捕获）统一剥离，保证输出路径干净
        if metadata.get("show_name"):
            metadata["show_name"] = re.sub(
                r"\s*-\s*(?:Extended|Unrated|Theatrical|Director'?s|Special|"
                r"Ultimate|Collector'?s|Restored)\s+(?:Edition|Cut)\s*$",
                "",
                metadata["show_name"],
                flags=re.IGNORECASE,
            ).strip()
            metadata["show_name"] = re.sub(
                r"\s*-\s*(?:Unrated|Extended)\s*$",
                "",
                metadata["show_name"],
                flags=re.IGNORECASE,
            ).strip()

        # 罗马数字季号（日漫）：同上，覆盖 show_name 兜底（file_stem）路径
        self._apply_roman_numeral_season(metadata)

        return metadata or {}

    def _apply_roman_numeral_season(self, metadata: Dict) -> None:
        """罗马数字季号（日漫）："Clevatess Ⅱ－魔獸之王與虛假的勇者傳承－ - 11"
        的 Ⅱ = 第二季。形态：主名 + 罗马数字 + 破折号分隔副标题；该副标题
        通常就是 TMDB 的季名（"魔獸之王與虛假的勇者傳承" = S2 季名），
        双重证据。某些 pattern 会把 show_name 拆碎只剩 "Ⅱ副标题"，此时用
        cleaned_name 找回主名。Final Fantasy VII 等无破折号分隔副标题的
        标题不匹配此形态，误伤风险低。
        """
        if (
            str(metadata.get("season")) in ("", "1", "None")
            and metadata.get("media_type") == "tv"
            and metadata.get("episode")
        ):
            _cl = metadata.get("cleaned_name") or ""
            if _cl:
                _rm = re.match(
                    r"^(?P<base>[A-Za-z][A-Za-z0-9 .'·]*?)\s*"
                    r"(?P<roman>[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ]|I{1,3}|IV|V|VI{0,3}|IX|X)\s*"
                    r"[－\-—:：]\s*(?P<sub>[一-鿿].+)$",
                    _cl,
                )
                if _rm:
                    _rom = {
                        "Ⅰ": "I",
                        "Ⅱ": "II",
                        "Ⅲ": "III",
                        "Ⅳ": "IV",
                        "Ⅴ": "V",
                        "Ⅵ": "VI",
                        "Ⅶ": "VII",
                        "Ⅷ": "VIII",
                        "Ⅸ": "IX",
                        "Ⅹ": "X",
                    }.get(_rm.group("roman"), _rm.group("roman"))
                    _sv = self._roman_to_digit(_rom)
                    if _sv:
                        metadata["season"] = str(_sv)
                        logger.info(
                            f"罗马数字季号: '{_rm.group('base')}' 的 "
                            f"{_rm.group('roman')} = 第{_sv}季"
                        )
                        # pattern 可能把 show_name 拆成只剩 "Ⅱ副标题"，
                        # 用主名恢复
                        if metadata.get("show_name", "")[:1] in "ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ":
                            metadata["show_name"] = _rm.group("base")
                        # 季名用于后续季名验证（搜索到 tv 后比对季名）
                        metadata["_season_title_hint"] = _rm.group("sub").strip(
                            "－-—:： "
                        )

    def _roman_to_digit(self, roman: str) -> Optional[int]:
        """将罗马数字转换为阿拉伯数字 (I-X)"""
        return roman_to_digit(roman)

    def _chinese_to_digit(self, cn_str: str) -> Optional[int]:
        """将中文数字转换为阿拉伯数字 (1-99)"""
        return chinese_to_digit(cn_str)

    def _extract_with_ai(self, filename: str, existing_metadata: Dict) -> Dict:
        """Use AI service to extract metadata from filename."""
        from .ai_parser import extract_with_ai

        return extract_with_ai(filename, existing_metadata)

    def _clean_filename_for_search(self, filename: str) -> str:
        """清理文件名，移除常见的修饰词和标记，为搜索做准备"""
        # 1. 移除后缀
        cleaned = os.path.splitext(filename)[0]

        # 1.5 预处理：将中文方括号转换为英文方括号，便于后续正则匹配
        # 这样可以统一处理 [xxx] 和 【xxx】 格式
        cleaned = cleaned.replace("【", "[").replace("】", "]")

        # 1.6 技术残留/字幕标签先整段剥离：旧标签循环按固定表逐个剥，
        # 顺序敏感会拆残（"hdr" 先吃 HDR10 留 "10"、"dts" 先吃 DTS-HD 留
        # "HD"、MA5.1 因 "5.1" 的 lookbehind 要求前置分隔符而漏剥、
        # 4Audios/特效字幕不在表内）。先整词移除后，循环只兜剩余
        cleaned = _TECH_RESIDUE_RE.sub(" ", cleaned)
        cleaned = _SUBTITLE_TAG_RE.sub(" ", cleaned)
        cleaned = re.sub(
            r"\s*[{[]tmdb(?:id)?\s*[-=]?\s*[0-9]*\s*[}\]]\s*", " ", cleaned
        )

        # 2. 预处理：移除括号内的技术参数和发布组
        # 质量标记正则表达式
        quality_patterns = r"HD|FHD|UHD|4K|1080p|720p|480p|360p|240p|2160p|2160|HDR|SDR|HDR10|Dolby\s*Vision|DV|dv|Dv|x264|x265|h264|h265|HEVC|AVC|MPEG4|10bit|AAC|DTS|DDP|TrueHD|Atmos|FLAC|AC3|DTS-HD|OPUS|BD|BDRip|BluRay|DVD|DVDRip|WEB|WEBRip|WEB-DL|REPACK|PROPER|INTERNAL|CHS|ENG|双语|字幕|中字|英字|简日内嵌|繁体|简体|日语版|国语版|粤语版|MP4|MKV|AVI|GB|BIG5|CHT|CHS|TC|SC|JAP|CN|JP|Dub|JP\s*Dub|TV|Web|AAC5|5\.1|7\.1|DTS"

        # 3. 移除发布组信息（方括号或末尾格式）
        cleaned = re.sub(r"\[YTS\.?LT?\]", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\-?\[[^\]]+\]", "", cleaned)
        cleaned = re.sub(r"\-?[A-Z]{2,6}$", "", cleaned)

        # 4. 移除质量标签和年份
        cleaned = re.sub(r"[\[\(]\d{4}[\]\)]", "", cleaned)
        cleaned = re.sub(r"(?<=[.\-])\d{4}[.\-]", "", cleaned)
        cleaned = re.sub(r"\s+\d{4}\s*$", "", cleaned)

        # 4.5 移除包含质量标记的圆括号内容（如 (1080p NF WEB-DL x265 10bit Silence)）
        # 质量标记关键词（不包含语言标签）
        quality_keywords = r"1080p|720p|480p|360p|2160p|4k|uhd|fhd|bluray|bdrip|web-dl|webrip|dvdrip|bd|dvd|web|x264|x265|h264|h265|hevc|dts|ac3|ddp|aac|dts-hd|truehd|atmos|flac|repack|proper|internal|5\.1|7\.1|10bit|NF|Netflix|Disney\+|HBO|Amazon|Prime|Apple\+"
        # 移除包含质量标记的圆括号内容
        cleaned = re.sub(
            r"\([^)]*(" + quality_keywords + r")[^)]*\)",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )

        # 移除质量标签（按点号或横杠分隔）
        quality_tags = [
            "1080p",
            "720p",
            "480p",
            "360p",
            "2160p",
            "4k",
            "uhd",
            "fhd",
            "10bit",
            "8bit",
            "bluray",
            "bdrip",
            "web-dl",
            "webrip",
            "hdtv",
            "dvdrip",
            "bd",
            "dvd",
            "web",
            "x264",
            "x265",
            "h264",
            "h265",
            "h.264",
            "h.265",
            "hevc",
            "sdr",
            "hdr",
            "xvid",
            "divx",
            "dts",
            "ac3",
            "ddp",
            "aac",
            "dts-hd",
            "truehd",
            "atmos",
            "flac",
            "repack",
            "proper",
            "internal",
            "5.1",
            "7.1",
            "GB",
            "JPSC",
        ]
        for tag in quality_tags:
            # 只吞 tag 后的分隔符，不吞前面的点：避免 "S01E05.2160p.WEB-DL" 删成
            # "S01E05WEB-DL" 粘连（既有行为导致搜索词残留 WEB-DL25fps 等）；
            # 用 lookbehind 保持「tag 前必须有点/横杠」语义，行首/词首的 Web/BD 等
            # 剧名字样（如 "Web.of.Lies"）不会被误删
            cleaned = re.sub(
                r"(?<=[.\-])" + re.escape(tag) + r"[.\-]?",
                "",
                cleaned,
                flags=re.IGNORECASE,
            )
            cleaned = re.sub(
                r"\s+" + re.escape(tag) + r"$", "", cleaned, flags=re.IGNORECASE
            )
        # 帧率标签（25fps/60fps/23.976fps 等）不参与固定列表，通用移除
        cleaned = re.sub(
            r"(?<=[.\-])\d+(?:\.\d+)?fps[.\-]?",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )

        # 单独处理语言标签（在括号内的语言标签，如 (JP)、(CN) 等）
        # 只移除括号内的纯语言标签，不影响其他内容
        language_tags_in_brackets = r"\((JP|CN|CHS|JAP|ENG|CHT|SC|TC)\)"
        cleaned = re.sub(language_tags_in_brackets, "", cleaned, flags=re.IGNORECASE)

        # 5. 移除所有方括号内容（包含技术参数的块、发布组、集号等）
        # 先移除方括号内容，保留剧名部分
        # 匹配 [集号] 格式 (纯数字)
        cleaned = re.sub(r"\[\d+(?:-\d+)?\]", "", cleaned)
        # 匹配 [S01] 季号格式
        cleaned = re.sub(r"\[S\d+\]", "", cleaned, flags=re.IGNORECASE)
        # 匹配 [OVAxx] 格式
        cleaned = re.sub(r"\[OVA\d+\]", "", cleaned, flags=re.IGNORECASE)
        # 匹配其他方括号内容（保留可能包含剧名的块）
        cleaned = re.sub(
            r"\[([^\]]+)\]",
            lambda m: (
                m.group(1)
                if m.group(1).replace("_", " ").replace(" ", "").isalnum()
                and len(m.group(1)) > 3
                else ""
            ),
            cleaned,
        )

        # 6. 移除常见的修饰符和季集信息 (Season 2, Episode 11 等)
        cleaned = re.sub(r"Season\s*\d+", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"第\d+季", "", cleaned)
        cleaned = re.sub(r"-\s*(\d{1,3})\s*(?=[.\s]|$)", r" \1 ", cleaned)

        # 特别移除末尾的罗马数字
        cleaned = re.sub(
            r"\s+(VIII|VII|VI|III|II|IX|IV|V|X|I)$", "", cleaned, flags=re.IGNORECASE
        )

        # 移除副标题
        subtitle_keywords = [
            r"篇",
            r"章",
            r"回",
            r"卷",
            r"部",
            r"季",
            r"传",
            r"特别篇",
            r"番外篇",
            r"外传",
            r"前传",
            r"后传",
        ]
        subtitle_pattern = (
            r"·.*?(?:" + "|".join(subtitle_keywords) + r")(?=$|\s|\.|\-|\(|\[|，|、)"
        )
        cleaned = re.sub(subtitle_pattern, "", cleaned)

        # 7. 最后清理符号和多余空格
        # 移除各种特殊字符
        cleaned = re.sub(r"\[|\]|\.|\_|\&|\+|\(|\)", " ", cleaned)
        # CJK 竖线（丨｜│——资源站纯装饰分隔符）直接删除：真实剧名无空格（"冬城丨猎凶"→"冬城猎凶"）
        cleaned = re.sub(r"丨|｜|│", "", cleaned)
        # 处理单独的连字符替换为空格
        cleaned = re.sub(r"(?<!\w)-(?!\w)", " ", cleaned)
        # 清理尾部残留的横杠和数字
        cleaned = re.sub(r"[\s\-]+\d*\s*$", "", cleaned)
        cleaned = re.sub(r"^\s*[\-]+\s*", "", cleaned)
        # 移除多余的空格
        cleaned = re.sub(r"\s+", " ", cleaned).strip()

        # 8. 最终检查：移除末尾的数字
        cleaned = re.sub(r"\s+\d+$", "", cleaned)

        # 针对剧名的额外优化：如果清理后太短，做最后保护
        if not cleaned:
            cleaned = filename

        return cleaned

    @staticmethod
    def _extract_english_title_from_path(file_path: str) -> str:
        """从 PT 文件名提取英文标题（剥离中文方括号与技术段），供中文名搜索失败时回退"""
        name = os.path.basename(str(file_path or ""))
        if not name:
            return ""
        name = re.sub(r"\[[^\]]*\]", " ", name)
        stem = os.path.splitext(name)[0]
        m = re.search(
            r"(?i)\b(?:s\d{1,2}e\d{1,4}|s\d{1,2}\b|\d{4}\b|\d{3,4}[pi]\b|\d{2,3}fps\b)",
            stem,
        )
        title = (stem[: m.start()] if m else stem).strip(" .-_")
        title = re.sub(r"[._]+", " ", title)
        title = re.sub(r"\s+", " ", title).strip()
        return title

    def _prepare_search_term(self, search_term: str) -> str:
        """准备搜索词，为TMDB搜索优化"""
        if not search_term:
            return ""
        prepared = re.sub(r"\s+", " ", search_term).strip()

        # 移除版本描述词 (日语版, 国语版 等；字幕/中字等整词标签由
        # _SUBTITLE_TAG_RE 负责——这里只剥词面 "字幕" 会留下 "内封/中文"
        # 残渣，挡住后续外文音译副标题剥离)
        version_patterns = r"日语版|国语版|粤语版"
        prepared = re.sub(version_patterns, "", prepared)

        # 移除技术残留词（24fps / H 264 / DD5 1 / 1080p 等）与字幕描述标签：
        # 混合中英文件名会把质量标签带进搜索词导致 TMDB 无结果
        prepared = _TECH_RESIDUE_RE.sub(" ", prepared)
        prepared = _SUBTITLE_TAG_RE.sub(" ", prepared)
        # 兜底剥离 tmdb 标记残渣（如 "{tmdb- }"，标记预处理失败时防御）
        prepared = re.sub(
            r"\s*[{[]tmdb(?:id)?\s*[-=]?\s*[0-9]*\s*[}\]]\s*", " ", prepared
        )

        # 将下划线替换为空格 (Jujutsu_Kaisen -> Jujutsu Kaisen)
        prepared = prepared.replace("_", " ")

        if re.search(r"[\u4e00-\u9fff]", prepared):
            prepared = re.sub(r"S\d+E\d+", "", prepared, flags=re.IGNORECASE)
            prepared = re.sub(r"S\d+", "", prepared, flags=re.IGNORECASE)
            prepared = re.sub(r"第\d+季(第\d+集)?", "", prepared, flags=re.IGNORECASE)
            prepared = re.sub(r"\d+集", "", prepared)
            # 移除括号中的年份，如 (2023)、（2023）
            prepared = re.sub(r"[（\(]\d{4}[）\)]", "", prepared)
            # 双标题/音译副标题剥离：中文剧名 + 空格 + 外文翻译/音译
            # （"小精灵2 Gremlins 2 - The New Batch" → "小精灵2"、
            # "砍人快乐 Freaky" → "砍人快乐"、"恶魔 அசுரன்" → "恶魔"、
            # "進擊的巨人 The Final Season" → "進擊的巨人"）。
            # 纯英文剧名（无中文）/纯中文剧名/续集号（"流浪地球 2"）/中文
            # 副标题（"三体 黑暗森林"）/演唱会均不受影响
            prepared = _strip_trailing_transliteration(prepared)
            prepared = prepared.strip()
        else:
            # 对于英文搜索词，只移除 SxxExx 格式，保留 Sxx 格式用于电视剧识别
            prepared = re.sub(r"S\d+E\d+", "", prepared, flags=re.IGNORECASE)
            # 保留 CamelCase 格式（如 BluRay），只对纯小写单词首字母大写
            prepared = re.sub(r"\b[a-z]", lambda m: m.group(0).upper(), prepared)
            prepared = re.sub(r"\s+", " ", prepared).strip()

        # 移除尾部残留的横杠/点（show_name 提取自 "剧名 - S04E02" 时可能带尾 "-"）
        prepared = re.sub(r"\s*[-–—]\s*$", "", prepared)
        # 兜底清理：剥年份后残留的空括号（如 "突袭2:暴徒 () DTSHD-MA" 的 ()）
        prepared = re.sub(r"[（(]\s*[）)]", " ", prepared)
        prepared = re.sub(r"\s*[（(]\d{4}(?:-\d{4})?[）)]\s*", " ", prepared)
        prepared = re.sub(r"\s*\.\s*$", "", prepared)
        # 剥离尾部发布组残留（show_name 兜底自整文件名时带 "-MA" 等）：
        # "突袭2:暴徒 -MA" -> "突袭2:暴徒"。剧名副标题不会是纯大写
        # 2-6 字母前缀横杠的形态，误伤风险低
        prepared = re.sub(r"\s*-\s*[A-Z][A-Za-z0-9]{1,5}\s*$", "", prepared)
        # 剥离版本后缀（"少年汉尼拔 - Unrated" / "与狼共舞 - Extended Edition"）：
        # 残留会污染搜索词导致 TMDB 搜索无结果
        prepared = re.sub(
            r"\s*-\s*(?:Extended|Unrated|Theatrical|Director'?s|Special|"
            r"Ultimate|Collector'?s|Restored)\s+(?:Edition|Cut)\s*$",
            "",
            prepared,
            flags=re.IGNORECASE,
        )
        prepared = re.sub(
            r"\s*-\s*(?:Unrated|Extended)\s*$",
            "",
            prepared,
            flags=re.IGNORECASE,
        )
        return prepared.strip()

    def _search_with_language(
        self,
        search_term: str,
        media_type_hint: str,
        year: Optional[str],
        language: Optional[str],
    ) -> List[Dict]:
        """
        基于语言的搜索辅助方法（支持分页，带 single-flight 合并与结果缓存）

        Args:
            search_term (str): 搜索词
            media_type_hint (str): 媒体类型提示
            year (Optional[str]): 年份
            language (Optional[str]): 搜索语言，如果为 None 则不限制语言，返回所有语言的结果

        Returns:
            List[Dict]: 搜索结果列表

        ⚙ 同一搜索词被并发调用（同一目录多集 / 多个 renamer 实例）时，
        只发起一次真实 TMDB 请求，其余调用等待并复用其结果；
        空结果也短时缓存（TTL），避免“识别失败”的搜索词被反复重试打爆 TMDB 限速。
        """
        cache_key = (search_term, media_type_hint, year, language)

        # 空结果短时缓存过期清理（防止 429/网络抖动后搜索词被永久标记失败）
        expiry = self._search_empty_ttl.get(cache_key)
        if expiry is not None and time.time() > expiry:
            self._search_cache.pop(cache_key, None)
            self._search_empty_ttl.pop(cache_key, None)

        cached = self._search_cache.get(cache_key)
        if cached is not None:
            logger.debug(f"TMDB 搜索缓存命中: {cache_key}")
            return list(cached)

        def _do_search() -> List[Dict]:
            """真实搜索流程（single-flight 的 leader 执行体）。"""
            results = []
            try:
                # 直接使用搜索词，不翻译；但先经 _prepare_search_term 清洗
                # （中文双标题剥离/去季集标记），否则脏 show_name 搜索必然 miss
                # （如 "小精灵2 Gremlins 2 - The New Batch remux ()" → "小精灵2"）
                final_search_term = (
                    self._prepare_search_term(search_term) or search_term
                )
                tmdb = self.tmdb_client

                # 安全地处理年份参数，避免无效年份导致搜索失败
                year_param = None
                if year:
                    try:
                        year_param = int(year)
                    except (ValueError, TypeError):
                        logger.warning(
                            f"无效的年份值: '{year}'，将不使用年份过滤条件进行搜索"
                        )
                        year_param = None

                # 搜索方法选择
                if media_type_hint == "tv":
                    method_name = "search_tv"
                elif media_type_hint == "movie":
                    method_name = "search_movie"
                else:
                    # ⚙ media_type 未知时用通用 multi 搜索，不能直接返回空：
                    # 本方法同时被「cleaned_name / 父目录名 / 截断 / LLM 兜底」
                    # 复用，而这些兜底恰恰最常发生在 media_type 判不出来时
                    # （纯英文文件名 + 中文目录名，如
                    # "影视/西西里的美丽传说/Melina.2000.UNCUT..."）。
                    # 此前 unknown 分支静默返回 []，等于父目录中文名兜底
                    # 与 LLM 兜底全部失效，识别必然失败
                    method_name = "search_video_show"

                # 1. 第一次搜索：使用年份参数（分页搜索）
                results = tmdb.search_all_pages(
                    method_name,
                    final_search_term,
                    max_pages=self.max_search_pages,
                    year=year_param,
                    language=language,
                )

                # 2. 降级搜索：如果没有找到结果且使用了年份参数，则去掉年份重新搜索
                if not results and year_param:
                    logger.info(
                        f"使用年份 {year_param} 搜索无结果，尝试去掉年份参数重新搜索"
                    )
                    results = tmdb.search_all_pages(
                        method_name,
                        final_search_term,
                        max_pages=self.max_search_pages,
                        year=None,
                        language=language,
                    )
                    if results:
                        logger.info(f"去掉年份后搜索到 {len(results)} 个结果")

                # 3. Web 搜索兜底：API 搜索无结果时爬取 TMDB 网站
                if not results and self.tmdb_client:
                    logger.info(
                        f"API 搜索无结果，尝试 TMDB 网站搜索兜底: '{final_search_term}'"
                    )
                    web_results = self.tmdb_client.search_web_fallback(
                        final_search_term,
                        language=language,
                        media_type=media_type_hint,
                    )
                    if web_results:
                        results = web_results
                        logger.info(f"TMDB 网站搜索返回 {len(results)} 个结果")
            except Exception as e:
                logger.error(f"语言搜索失败: {e}")

            # 占位条目过滤：TMDB "Untitled ..." 为未定名占位，被兜底链误选会产生
            # "Untitled RSS film-原名" 式错误入库（脱口秀/纪录片单本多例实证）
            results = [
                r for r in results
                if not re.match(
                    r"(?i)^untitled\b",
                    str(r.get("title") or r.get("name") or r.get("original_name") or ""),
                )
            ]
            return results

        results = self._search_cache.get_or_create(cache_key, _do_search)
        if not results:
            # 空结果短时缓存：失败结论在短时间内稳定，避免同词反复重试
            self._search_empty_ttl[cache_key] = time.time() + _SEARCH_EMPTY_TTL
            logger.debug(f"TMDB 搜索空结果已缓存 {_SEARCH_EMPTY_TTL}s: {cache_key}")
        return list(results) if results else results

    def _cross_language_search(
        self,
        search_term: str,
        media_type_hint: Optional[str],
        search_year: Optional[str],
        prepared_search_term: Optional[str] = None,
    ) -> List[Dict]:
        """跨语言搜索（``language=None``）+ 通用 ``search_video_show`` 兜底

        TMDB 的索引按语言分片：同一条目在 zh-CN / en-US 下 命中与否不同，
        只以原名（日文/韩文/英文原名）收录的条目在指定语言时常常匹配不到
        （如 GROTESQQQUE 2026 只靠原名才能搜到）。所以第一次搜索 0 条或
        结果不足/不精确时，用不限定语言的搜索再打一枪。

        Args:
            search_term: 原始搜索词（``prepared_search_term`` 为空时使用）
            media_type_hint: ``movie`` / ``tv`` / None（None 时 movie+tv 都搜）
            search_year: 年份过滤（tv 通常为 None）
            prepared_search_term: 已清洗的搜索词（优先）

        Returns:
            TMDB 结果列表（可能为空）；未初始化 TMDB 客户端时返回空列表
        """
        term = prepared_search_term or search_term
        if not term:
            return []

        results: List[Dict] = []
        if media_type_hint:
            results = list(
                self._search_with_language(term, media_type_hint, search_year, None)
                or []
            )
        else:
            # 媒体类型不确定：电影和电视剧都搜
            tv_results = self._search_with_language(term, "tv", search_year, None) or []
            movie_results = (
                self._search_with_language(term, "movie", search_year, None) or []
            )
            results = list(tv_results) + list(movie_results)

        if results:
            return results

        # 指定/通用类型都 miss 时，再用不限类型的 search_video_show 试一次
        if not self.tmdb_client:
            return []
        general_results = self.tmdb_client.search_all_pages(
            "search_video_show",
            term,
            max_pages=self.max_search_pages,
            year=search_year,
            language=None,  # 不限制语言
        )
        return list(general_results or [])

    def _resolve_ambiguous_media_type_via_tmdb(
        self, metadata: Dict, year: Optional[Union[int, str]]
    ) -> Optional[str]:
        """
        当媒体类型置信度较低（模糊）时，使用 TMDB multi 搜索（不传年份）判定类型：
        在搜索结果中按年份本地筛选，判断该名称对应的是电影还是电视剧。

        Args:
            metadata: 元数据（需包含 show_name）
            year: 目标年份（用于本地筛选，可能是 str 或 int）

        Returns:
            'tv' | 'movie' | None（无法判定时返回 None，保持原判断）
        """
        if not self.tmdb_client:
            return None
        show_name = metadata.get("show_name", "")
        if not show_name or not year:
            return None

        # 年份转 int，便于比较
        try:
            target_year = int(str(year)[:4])
        except (ValueError, TypeError):
            logger.debug(f"模糊类型判定: 无效年份 '{year}'，跳过")
            return None

        search_term = self._prepare_search_term(show_name)
        if not search_term:
            return None

        # 缓存 key，避免批量处理时重复请求
        cache_key = ("_type_resolve", search_term, target_year)

        def _resolve_type() -> Optional[str]:
            """multi 搜索 + 年份筛选 + 类型判定（single-flight 的 leader 执行体）。"""
            try:
                # 不传年份，multi 搜索同时返回电影和电视剧结果
                multi_results = self.tmdb_client.search_all_pages(
                    "search_multi",
                    search_term,
                    max_pages=1,
                    year=None,
                    language="zh-CN",
                )
            except Exception as e:
                logger.error(f"模糊类型判定 multi 搜索失败: {e}")
                return None

            if not multi_results:
                return None

            # 按年份本地筛选，分离匹配的电影和电视剧
            tv_matched = []
            movie_matched = []
            for result in multi_results:
                mtype = result.get("media_type")
                if mtype == "tv" and self._result_matches_year(
                    result, target_year, is_tv=True, metadata=metadata
                ):
                    tv_matched.append(result)
                elif mtype == "movie" and self._result_matches_year(
                    result, target_year, is_tv=False, metadata=metadata
                ):
                    movie_matched.append(result)

            # 只有单一类型匹配才判定，否则保持原判断
            if tv_matched and not movie_matched:
                # ⚙ 单文件剧集形态校验：没有任何季/集信号（无 season/episode、
                # 无 SxxExx/第N集/EP、非裸集号）的独立视频文件，"仅年份匹配"
                # 的同名剧集结果可能是年份撞车（如 "假面-2015-国语7.0.mp4"
                # 撞上 2015 韩剧《假面》首播年），不锁定 tv，保持模糊交由
                # TMDB 匹配阶段双类型裁决（电影目录下 tv 候选会被排除）
                if not self._filename_has_episode_form(metadata):
                    logger.info(
                        f"模糊类型判定: '{search_term}' ({target_year}) 仅 tv 命中，"
                        f"但文件无剧集形态信号，拒绝锁定 tv（疑似同名撞车）"
                    )
                    resolved = None
                else:
                    resolved = "tv"
            elif movie_matched and not tv_matched:
                resolved = "movie"
            else:
                resolved = None

            logger.info(
                f"模糊类型判定: '{search_term}' ({target_year}) "
                f"-> {resolved or '无法判定'} "
                f"(tv匹配{len(tv_matched)}个, movie匹配{len(movie_matched)}个)"
            )
            return resolved

        # get_or_create 自带缓存命中与并发合并；
        # cache_none=True：无法判定（None）也缓存，避免反复 multi 搜索
        return self._type_resolve_cache.get_or_create(
            cache_key, _resolve_type, cache_none=True
        )

    def _result_matches_year(
        self, result: Dict, target_year: int, is_tv: bool, metadata: Dict
    ) -> bool:
        """检查 TMDB 搜索结果是否匹配目标年份"""
        if is_tv:
            # 电视剧：优先匹配首播年份
            first_air = result.get("first_air_date", "")
            if first_air:
                try:
                    if int(first_air.split("-")[0]) == target_year:
                        return True
                except (ValueError, TypeError):
                    pass
            # 其次匹配季播出年份（目录年份可能是某季播出年份而非首播年份）
            try:
                if (
                    self._get_season_year_boost(
                        int(result["id"]), target_year, metadata.get("season")
                    )
                    > 0
                ):
                    return True
            except (ValueError, TypeError, KeyError):
                pass
            return False
        else:
            # 电影：匹配上映年份（±1 容差——目录年份常为首映/电影节年份，
            # 与 TMDB 上映年份可能有 1 年偏差：
            # 《女巫》(The Witch) 目录 2015 / TMDB 2016-02-19，
            # 《绅士们》目录 2019 / TMDB 2020-01-01，若严格相等则 movie 匹配
            # 失败，只剩 tv《好女巫》2015 首播命中 → 电影被误判成剧集）
            release_date = result.get("release_date", "")
            if release_date:
                try:
                    return abs(int(release_date.split("-")[0]) - target_year) <= 1
                except (ValueError, TypeError):
                    pass
            return False

    def _get_season_year_boost(
        self, tmdb_id: int, target_year: int, target_season: Optional[int] = None
    ) -> int:
        """检查TMDB剧集的各季播出年份是否匹配目标年份，返回加分值（0或500）

        Args:
            tmdb_id: TMDB ID
            target_year: 文件名中的目标年份
            target_season: 文件名中的季号（可选）；传入时只检查对应季
        """
        # metadata["season"] 可能为 str，统一转 int
        if isinstance(target_season, str):
            try:
                target_season = int(target_season)
            except (ValueError, TypeError):
                target_season = None
        # 缓存键必须包含 target_year：同 (tmdb_id, season) 对不同目标年份的
        # 判定结果不同（匹配才 +500），否则会互相污染导致漏加分
        cache_key = (tmdb_id, target_season, target_year)

        def _calc_boost() -> int:
            """真正查询 TMDB 季播出年份（single-flight 的 leader 执行体）。"""
            try:
                details = self.tmdb_client.get_tv_details(tmdb_id)
                if details and "seasons" in details:
                    for season in details["seasons"]:
                        season_number = season.get("season_number")
                        # 跳过第0季（Specials），除非目标季号也是0
                        if season_number == 0 and target_season != 0:
                            continue
                        # 如果指定了目标季号，只检查对应季
                        if target_season is not None and season_number != target_season:
                            continue
                        season_air_date = season.get("air_date", "")
                        if season_air_date:
                            season_year = season_air_date.split("-")[0]
                            if season_year == str(target_year):
                                logger.info(
                                    f"TMDB ID {tmdb_id} 第{season_number}季播出年份 {season_year} "
                                    f"匹配目标年份 {target_year}，+500 分"
                                )
                                return 500
                # 兜底：用剧集首播年份匹配（适用于季信息不完整的新剧）
                if details:
                    first_air = details.get("first_air_date", "")
                    if first_air:
                        first_air_year = first_air.split("-")[0]
                        if first_air_year == str(target_year):
                            logger.info(
                                f"TMDB ID {tmdb_id} 首播年份 {first_air_year} 匹配目标年份 {target_year}，+500 分"
                            )
                            return 500
            except Exception as e:
                logger.debug(f"获取TMDB剧集详情失败 (ID: {tmdb_id}): {e}")
            return 0

        return self._season_year_boost_cache.get_or_create(cache_key, _calc_boost)

    def _get_tv_episode_capacity(
        self, tmdb_id: int
    ) -> Optional[Tuple[int, Dict[int, int]]]:
        """查询 TMDB 剧集的集数容量，用于按文件集号剔除不可能的候选。

        Returns:
            (总集数, {季号: 该季集数})；TMDB 详情缺失、请求失败或完全是
            空壳条目时返回 None（表示容量未知，调用方不得据此剔除候选）。
        """
        tmdb_client = self.tmdb_client
        if tmdb_client is None:
            return None
        try:
            cache_key = int(tmdb_id)
        except (TypeError, ValueError):
            return None

        def _calc() -> Optional[Tuple[int, Dict[int, int]]]:
            """真实查 TMDB 详情（single-flight 的 leader 执行体）。"""
            try:
                details = tmdb_client.get_tv_details(tmdb_id)
            except Exception as e:
                logger.debug(f"获取剧集集数容量失败 (ID: {tmdb_id}): {e}")
                return None
            if not details:
                return None
            try:
                total = int(details.get("number_of_episodes") or 0)
            except (TypeError, ValueError):
                total = 0
            season_counts: Dict[int, int] = {}
            for season in details.get("seasons") or []:
                try:
                    season_number = int(season.get("season_number"))
                    episode_count = int(season.get("episode_count") or 0)
                except (TypeError, ValueError):
                    continue
                season_counts[season_number] = episode_count
            if total <= 0 and not any(season_counts.values()):
                return None
            return total, season_counts

        # 不做 None 负缓存：容量缺失/请求失败不该被固化为「未知」，
        # 否则同一 ID 的后续文件永远失去集号校验（成功结果会被 TMDBClient
        # 的请求缓存兜底，重复探测成本极低）
        return self._tv_episode_capacity_cache.get_or_create(cache_key, _calc)

    def _entry_can_hold_episode(self, tmdb_id: int, metadata: Dict) -> Optional[bool]:
        """单个 tv 条目能否容纳文件的集号（单条目版集数容量校验）。

        与 `_filter_candidates_by_episode_capacity` 的「集号硬约束」语义一致，
        但用于**单条目**场景（名称缓存命中 / 已有 tmdb_id 的快速路径）——
        这时没有候选可对比，只能直接判容量。（那个方法是给 ≥2 个 tv 候选
        之间的消歧用的，单条目会被它直接放行。）

        典型场景：《大主宰》同名双条目——2019 年 id=102008 只有 12 集，
        2023 年番 id=226045 共 104 集；缓存被前者污染后，E98 的文件会被链到
        只收录 12 集的条目并把年份覆盖成 2019。

        Returns:
            True: 容量装得下；False: 容量已知且装不下；
            None: 无集号/容量未知（调用方不得据此丢弃条目）
        """
        episode = metadata.get("episode")
        if episode is None:
            return None
        matched = re.match(r"\d+", str(episode).strip())
        if not matched:
            return None
        ep_num = int(matched.group())
        if ep_num <= 0:
            return None

        capacity = self._get_tv_episode_capacity(tmdb_id)
        if not capacity:
            return None
        total, season_counts = capacity

        season_int: Optional[int] = None
        season = metadata.get("season")
        if season is not None and str(season).strip().isdigit():
            season_int = int(str(season).strip())
        # 默认补的 season=1 不可信：只按总集数校验（同候选过滤策略）
        if season_int is not None and not self._has_explicit_season(metadata):
            season_int = None

        limit = total
        if season_int is not None and season_counts.get(season_int, 0) > 0:
            limit = season_counts[season_int]
        if limit and limit > 0 and ep_num > limit:
            return False
        return True

    def _filter_candidates_by_episode_capacity(
        self, candidates: List[Dict], metadata: Dict, label: str = ""
    ) -> List[Dict]:
        """按文件集号剔除「集数容量不可能包含该集」的 tv 候选。

        同名剧集在 TMDB 常见「电视剧 + 动漫」双条目（《凡人修仙传》：2025
        真人剧共 30 集 / 2020 动画共 206 集）。仅凭年份加分或热度，194 集的
        国漫文件会被目录年份 2025 的真人剧条目吸走。集号是硬约束：总集数
        （或显式季的集数）小于文件集号的条目一定不是本文件所属条目，
        应在年份/热度打分之前先剔除。

        ⚠ 只做 tv 候选之间的消歧，且必须有「正向替代」才剔除：
        - 只有一个 tv 候选时不剔——TMDB 对在播剧集常「只收录 1 集」
          （《真男人》S02 仅收录 1 集，文件却是 S02E05），按容量剔除会把
          唯一标题精确匹配的 tv 候选挤掉，退化成 movie/其他条目；
        - 没有任何 tv 候选能容纳集号时不剔——集号可能误解析或 TMDB 未更新，
          保留原候选让年份/热度裁决；
        - movie 等非 tv 候选不参与判定、也不会因 tv 被剔除而受益。

        其余保守策略：
        - 候选不足 2 个、无集号：原样返回；
        - 容量未知（详情缺失 / 集数为 0）视为通过，不剔除；
        - 季号是解析器补的默认值（无显式季标记）时只按总集数判定，
          避免把「集号跨季连续编号、TMDB 按季拆分」的剧集误杀。
        """
        if len(candidates) < 2:
            return candidates
        # 仅在 ≥2 个 tv 候选之间消歧（单 tv 候选无歧义可消，见 docstring）
        if len([r for r in candidates if r.get("media_type") == "tv"]) < 2:
            return candidates
        episode = metadata.get("episode")
        if episode is None:
            return candidates
        matched = re.match(r"\d+", str(episode).strip())
        if not matched:
            return candidates
        ep_num = int(matched.group())
        if ep_num <= 0:
            return candidates

        season_int: Optional[int] = None
        season = metadata.get("season")
        if season is not None and str(season).strip().isdigit():
            season_int = int(str(season).strip())
        # 默认补的 season=1 不可信：只按总集数校验
        if season_int is not None and not self._has_explicit_season(metadata):
            season_int = None

        remaining: List[Dict] = []
        dropped: List[str] = []
        # 能容纳集号（或容量未知）的 tv 候选数 = 「正向替代」个数：
        # 为 0 时不得剔除任何候选（否则唯一的 tv 精确匹配会出局）
        passed_tv = 0
        probed = 0
        for result in candidates:
            if result.get("media_type") != "tv":
                remaining.append(result)
                continue
            tmdb_id = result.get("id")
            if not tmdb_id or probed >= _EPISODE_CAPACITY_PROBE_LIMIT:
                remaining.append(result)
                passed_tv += 1
                continue
            probed += 1
            capacity = self._get_tv_episode_capacity(tmdb_id)
            if not capacity:
                remaining.append(result)
                passed_tv += 1
                continue
            total, season_counts = capacity
            limit = total
            scope = f"总集数 {total}"
            if season_int is not None and season_counts.get(season_int, 0) > 0:
                limit = season_counts[season_int]
                scope = f"第{season_int}季 {limit} 集"
            if limit > 0 and ep_num > limit:
                dropped.append(
                    f"{result.get('name') or result.get('title')}"
                    f"(id={tmdb_id}, {scope})"
                )
                continue
            remaining.append(result)
            passed_tv += 1

        if not dropped:
            return candidates
        if not passed_tv:
            logger.warning(
                f"{label}集数容量过滤：tv 候选（{'; '.join(dropped)}）的集数都"
                f"小于文件集号 E{ep_num}，无可用替代，保留原候选"
                f"（疑 TMDB 未更新或集号误解析）"
            )
            return candidates
        logger.info(
            f"{label}集数容量过滤：文件 E{ep_num} 剔除 {len(dropped)} 个容量不足候选 "
            f"({'; '.join(dropped)})，剩余 {passed_tv} 个 tv 候选"
        )
        return remaining

    def _infer_season_from_year(self, tmdb_id: int, target_year: str) -> Optional[int]:
        """用年份反推季号：查 TMDB 剧集季列表，恰一个季的播出年份匹配时返回该季号。

        适用场景："死神 千年血战篇 -祸进谭（2026）更新至7集/01.mp4" 的文件名没有季号，
        但目录年份 2026 是某一季的播出年份（如 Season 04），
        反推后应识别为 S04 而不是默认的 S01。

        Returns:
            季号；无匹配 / 多个季同年（无法唯一确定）时返回 None
        """
        cache_key = (int(tmdb_id), str(target_year)[:4])

        tmdb_client = self.tmdb_client
        if tmdb_client is None:
            return None

        def _calc() -> Optional[int]:
            """真实查 TMDB 详情（single-flight 的 leader 执行体）。"""
            try:
                details = tmdb_client.get_tv_details(tmdb_id)
                if not details or "seasons" not in details:
                    return None
                matched = [
                    s.get("season_number")
                    for s in details["seasons"]
                    if s.get("season_number") not in (None, 0)
                    and str(s.get("air_date", ""))[:4] == str(target_year)[:4]
                ]
                if len(matched) == 1:
                    return int(matched[0])
                if len(matched) > 1:
                    logger.debug(
                        f"年份反推季号: TMDB ID {tmdb_id} 有多个季播出年份 "
                        f"{target_year}（{matched}），无法唯一确定，放弃"
                    )
            except Exception as e:
                logger.debug(f"年份反推季号失败 (ID: {tmdb_id}): {e}")
            return None

        return self._season_infer_cache.get_or_create(cache_key, _calc, cache_none=True)

    @staticmethod
    def _has_explicit_season(metadata: Dict) -> bool:
        """检查文件名/目录名是否有显式季标记（S01 / 第1季 / Season 1 / 第一季）。

        GuessIt 对只有集号的裸文件名会默认补 season=1（如 `第3集 4K.mkv`），
        这类「默认值」不能被当作可信季号——目录年份可能是某一季的播出年份，
        需要允许年份反推覆盖；显式标记则始终尊重。
        """
        hay = " ".join(
            str(metadata.get(k) or "")
            for k in ("show_name", "cleaned_name", "original_filename")
        )
        return bool(
            re.search(
                r"(?i)(?:^|[\s\-_.(（])s\d{1,2}(?:e\d+)?(?:$|[\s\-_.)）])|"
                r"第\d+季|第[一二三四五六七八九十百]+季|"
                r"(?:^|[\s\-_.(（])season\s*\d+",
                hay,
            )
        )

    def _filename_has_episode_form(self, metadata: Dict) -> bool:
        """文件名/元数据是否带剧集形态信号（单文件独立视频 vs 剧集文件）。

        剧集形态信号 = 已解析出 season/episode、文件名含显式季/集标记
        （SxxExx / 第N季 / 第N集话 / EPxx / Season N / OVA / SP / 独立 E##
        / 裸 Sxx），或文件主干是裸集号（01.mp4 / 210 4K 的 210）。

        没有任何这些信号时，一个「单文件 + 年份 + 音频/评分标注」的独立视频
        更可能是电影（如 "假面-2015-国语7.0.mp4"），不应被仅年份撞车的同名
        剧集（2015 韩剧《假面》首播年恰好 2015）锁定成 TV。

        无文件上下文的调用（单元测试直传精简 metadata）视为有剧集形态，
        保持旧行为。
        """
        if metadata.get("season") or metadata.get("episode"):
            return True
        fp = str(metadata.get("original_filename") or metadata.get("file_path") or "")
        if not fp:
            # 无文件上下文（单元测试直传精简 metadata / 缓存别名路径）：
            # 无法判断文件形态，保守视为有剧集形态，保持旧行为
            return True
        if re.search(
            r"(?i)(?:^|[^a-z0-9])s\d{1,2}e\d{1,4}(?:[^a-z0-9]|$)"
            r"|第\d{1,4}季|第\d{1,4}[集话話]"
            r"|(?:^|[^a-z0-9])ep\d{1,4}(?:[^a-z0-9]|$)"
            r"|season\s*\d+"
            r"|(?:^|[^a-z0-9])e\d{1,4}(?=[^a-z0-9]|$)"
            r"|(?:^|[^a-z0-9])s\d{1,2}(?:[^a-z0-9]|$)"
            r"|(?:^|[^a-z0-9])(?:ova|sp)\s*\d*(?:[^a-z0-9]|$)",
            fp,
        ):
            return True
        # 裸集号文件（01/02/210...）：排除年份形状（1917/2015，4 位）
        stem = Path(fp).stem
        if stem.strip().isdigit() and len(stem.strip()) <= 3:
            return True
        return False

    def _tv_candidate_admissible(self, metadata: Dict) -> bool:
        """tv 候选是否可选：必须有剧集证据，否则宁可不识别也不误配 tv。

        剧集证据 = ① 已解析出 season/episode（含紧凑后缀等弱信号，交 TMDB
        双类型裁决）；② 文件名含显式季/集标记（SxxExx/第N季/第N集话/EP/
        Season N/OVA/SP/独立 E##/裸 Sxx）；③ 裸集号文件（01.mp4/210）；
        ④ 中文剧名目录下的数字开头文件（L2 路径上下文：斗破丨苍穹/210 4K）；
        ⑤ 路径处于剧集布局（剧集/动漫/韩剧... 分类目录、Season 目录、
        中文剧名父目录——"云之羽/云之羽.mkv"）。

        全无剧集证据的独立视频文件（如 "假面-2015-国语7.0.mp4"）不具备
        剧集形态——宁可识别失败（类型留空/走目录兜底），也不得把同名撞车的
        电视剧结果输出为 tv。电影目录场景由调用方按电影语义先行排除。
        """
        if metadata.get("season") or metadata.get("episode"):
            return True
        fp = str(metadata.get("original_filename") or metadata.get("file_path") or "")
        if not fp:
            # 无文件上下文（单元测试直传精简 metadata）：保守允许，保持旧行为
            return True
        path = Path(fp)
        stem = path.stem
        parent = path.parent.name
        if re.search(
            r"(?i)(?:^|[^a-z0-9])s\d{1,2}e\d{1,4}(?:[^a-z0-9]|$)"
            r"|第\d{1,4}季|第\d{1,4}[集话話]"
            r"|(?:^|[^a-z0-9])ep\d{1,4}(?:[^a-z0-9]|$)"
            r"|season\s*\d+"
            r"|(?:^|[^a-z0-9])e\d{1,4}(?=[^a-z0-9]|$)"
            r"|(?:^|[^a-z0-9])s\d{1,2}(?:[^a-z0-9]|$)"
            r"|(?:^|[^a-z0-9])(?:ova|sp)\s*\d*(?:[^a-z0-9]|$)",
            fp,
        ):
            return True
        # 裸集号文件（01/02/210...）：排除 4 位年份形状
        if stem.strip().isdigit() and len(stem.strip()) <= 3:
            return True
        # 中文剧名目录下的数字开头文件（L2 路径上下文：斗破丨苍穹/210 4K.mkv）
        if re.match(r"^\d{1,4}", stem.strip()) and _is_chinese_show_dir(parent):
            return True
        # 剧集布局目录上下文
        for _seg in fp.replace("\\", "/").split("/"):
            if _seg.upper() in _TV_LAYOUT_WORDS:
                return True
            if re.match(r"(?i)^(?:season\s*\d+|s\d+|第\d+季|specials?|sp\d*)$", _seg):
                return True
        if parent and _is_chinese_show_dir(parent):
            return True
        return False

    def _tv_candidate_inadmissible(self, metadata: Dict) -> bool:
        """tv 候选是否不可选：电影目录硬规则或缺少剧集证据。

        电影目录（或 movie hint 之外的目录结构）本身即电影语义——与
        [电影目录] 识别失败兜底策略一致（用户把文件放进电影目录即电影语义）
        ——无条件排除 tv 候选；通用目录下，无任何剧集证据（无 season/episode、
        无显式季/集标记、非裸集号、非剧集布局目录）的单文件也不得输出 tv。
        两条件任意满足即剔除 tv 候选（宁识别失败留空类型，也不误配电视剧）。
        """
        if re.search(
            r"(?:^|[/\\])(?:电影|Movies)(?:[/\\]|$)",
            str(metadata.get("original_filename", "")).replace("\\", "/"),
        ):
            # ⚙ 电影目录硬规则让位于显式剧集证据：文件自带 SxxExx / 第N集 /
            # Season 标记（或位于 Season 1 / 第X季 剧集布局目录）时，剧集证据
            # 强于目录语义——用户可能把剧集误放进「电影/H/」首字母分类目录
            # （如 黑礁.Black.Lagoon.S01E04.2006…mkv），不得按电影语义误杀；
            # 无任何剧集证据时才认定「电影目录 = 电影语义」排除 tv 候选
            if self._tv_candidate_admissible(metadata):
                return False
            return True
        return not self._tv_candidate_admissible(metadata)

    def _ensure_season(self, metadata: Dict, entry_year: Optional[str] = None) -> None:
        """season 缺失或仅默认值 1 时补齐：优先用目录年份反推 TMDB 季号。

        供各识别路径（完整搜索 / name_key 快速路径 / 缓存命中路径）统一调用，
        保证同剧多集、跨季目录的 season 一致。

        Args:
            metadata: 待补齐的元数据
            entry_year: 入口目录年份（识别过程中 metadata['year'] 会被 TMDB
                首播年份覆盖，反推季号必须用目录年份——它通常是某季的播出年份）
        """
        if metadata.get("episode") is None or metadata.get("episode") == "":
            return
        season = metadata.get("season")
        year = entry_year or metadata.get("year")
        tmdb_id = metadata.get("tmdb_id")

        def _try_infer() -> Optional[int]:
            """尝试用年份反推季号。"""
            if not year or not tmdb_id:
                return None
            try:
                return self._infer_season_from_year(int(tmdb_id), str(year)[:4])
            except (TypeError, ValueError):
                return None

        if season:
            # season 已存在：显式季标记（S01/第1季/Season 1）始终尊重；
            # 若只是 GuessIt 的默认值 1（无显式标记）且带目录年份，
            # 允许反推覆盖——"一念永恒 完结季（2026）" season 被补成 1，
            # 实际可能是 Season 4（2026 播出）
            if self._has_explicit_season(metadata):
                return
            if str(season).strip() in ("1", "01"):
                inferred = _try_infer()
                if inferred and int(inferred) != int(season):
                    metadata["season"] = inferred
                    logger.info(
                        f"按年份反推季号(覆盖默认1): "
                        f"'{metadata.get('show_name', '')}' ({year}) -> Season {inferred}"
                    )
                return
            return

        # season 缺失：先反推，反推不到默认第 1 季
        inferred = _try_infer()
        if inferred:
            metadata["season"] = inferred
            logger.info(
                f"按年份反推季号: '{metadata.get('show_name', '')}' "
                f"({year}) -> Season {inferred}"
            )
            return
        metadata["season"] = 1

    # ============ LLM 规则学习（AI 教程序识别） ============

    def _learn_episode_rule(
        self, filenames: List[str], show_name: str
    ) -> Optional[re.Pattern]:
        """调一次 LLM 让 AI 总结这批文件名的集号提取规律，返回可编译正则。

        只返回"捕获组1为集号"的安全正则；若 LLM 未给出有效规律或返回非法正
        则则返回 None（调用方丢弃，不影响现有逐文件 LLM 兜底）。
        """
        translator = self.llm_translator
        if translator is None:
            return None
        sample_lines = "\n".join(f"- {f}" for f in filenames[:8])
        prompt = f"""以下是同一部剧《{show_name}》目录下的多个视频文件名，
现有解析规则无法从中提取集号（episode）：
{sample_lines}

请分析这些文件名的共同命名规律，找出集号在文件名中的位置，
并【只输出一个 Python 正则表达式】（re 模块语法），要求：
1. 捕获组 1 必须是集号数字（\\d+）
2. 该正则要能对这 8 个以内的样本全部提取出合理的集号
3. 不要任何解释文字、markdown 代码块或 JSON，只输出正则本身
4. 如果样本之间没有共同规律（集号位置不固定），输出 None

示例：
- 若文件名是 "02 balabala.mp4"、"03 xxx.mp4"，正则可为：^(\\d+) 
- 若文件名是 "S01E05 sub.mkv"、"S01E06 hd.mkv"，正则可为：^S\\d+E(\\d+)
- 若文件名是 "第2集 备注.mp4"、"第3集 备注.mp4"，正则可为：^第(\\d+)集
"""
        try:
            content = translator.ask(prompt, temperature=0.1)
        except Exception as e:
            logger.warning(f"LLM 规则学习调用失败: {e}")
            return None
        if not content:
            logger.warning("LLM 规则学习返回空")
            return None
        pattern_str = content.strip().strip("`").strip()
        # 去掉可能的 markdown 代码块围栏
        if pattern_str.startswith("python") or pattern_str.startswith("re"):
            pattern_str = pattern_str.split("\n", 1)[-1]
        if pattern_str.startswith("```"):
            pattern_str = pattern_str.strip("`").strip()
        if not pattern_str or pattern_str.upper() == "NONE":
            return None
        # 验证：能编译 + 捕获组存在 + 对样本全部提取出合理集号才接受
        try:
            compiled = re.compile(pattern_str)
        except re.error as e:
            logger.warning(f"LLM 规则学习返回非法正则 '{pattern_str}': {e}")
            return None
        if compiled.groups < 1:
            logger.warning(f"LLM 规则学习正则无捕获组: {pattern_str}")
            return None
        valid = 0
        for f in filenames:
            m = compiled.search(f)
            if m and m.group(1) and m.group(1).isdigit():
                ep = int(m.group(1))
                if 1 <= ep <= 10000:
                    valid += 1
        # 验证：对样本全部（或至少一半，单文件则 1 个）提取出合理集号才接受
        need = max(1, len(filenames) // 2)
        if valid < need:
            logger.warning(
                f"LLM 规则学习正则仅命中 {valid}/{len(filenames)} 个样本（需 {need}），丢弃"
            )
            return None
        logger.info(f"LLM 规则学习成功: '{pattern_str}' 命中 {valid}/{len(filenames)}")
        return compiled

    def _collect_episode_fail(
        self, file_path: Union[str, Path], metadata: Dict
    ) -> None:
        """确保当前文件能提取出集号：无可用规则时立即调一次 LLM 学习并回填。

        原「累积 ≥2 样本再学习」会令每种新命名形态的第一个文件识别失败；
        改为「第一次遇到新形态就学习」：episode 为空时调一次 LLM 总结规律、
        固化成 pattern，并立即回填当前文件——第一个文件也能识别成功，
        后续同目录同类文件直接命中缓存规则（零 LLM）。

        学习失败（LLM 无规律/验证不过）会记录防重标记，避免每个文件重复调 LLM。
        """
        if not self._llm_fallback_enabled or self.llm_translator is None:
            return
        try:
            path = Path(str(file_path))
        except Exception:
            return
        if not path.parent or not path.parent.name:
            return
        parent = str(path.parent)
        # 已有规则直接应用
        if self._learned_episode_rules.get(parent) is not None:
            self._apply_learned_rule(file_path, metadata)
            return
        with self._episode_fail_lock:
            # 正在学习或已学习失败（防重），不再触发
            if self._episode_learning.get(parent):
                return
            if parent in self._episode_failed_learning:
                return
            self._episode_learning[parent] = True
        show_name = (
            metadata.get("show_name")
            or metadata.get("parent_show_name", "")
            or path.parent.name
        )
        try:
            # 单文件也立即学习（样本不足时 LLM 也能从上下文猜规律）；
            # 样本池里有历史失败文件时一并带上，提高规律准确性
            with self._episode_fail_lock:
                pool = self._episode_fail_pool.get(parent, [])
                samples = list(pool)
            if path.name not in samples:
                samples.append(path.name)
            compiled = self._learn_episode_rule(samples, show_name)
            if compiled is not None:
                self._learned_episode_rules[parent] = compiled
                # 立即回填当前文件
                self._apply_learned_rule(file_path, metadata)
                return
            # 学习失败：记录防重 + 保留样本供后续（若有新样本）再试
            with self._episode_fail_lock:
                self._episode_failed_learning.add(parent)
                pool = self._episode_fail_pool.setdefault(parent, [])
                if path.name not in pool:
                    pool.append(path.name)
        finally:
            with self._episode_fail_lock:
                self._episode_learning[parent] = False

    def _apply_learned_rule(self, file_path: Union[str, Path], metadata: Dict) -> Dict:
        """应用已学到的集号提取规则（同目录 LLM 规则），命中则回填 episode。"""
        try:
            path = Path(str(file_path))
            rule = self._learned_episode_rules.get(str(path.parent))
            if rule is None:
                return metadata
            m = rule.search(path.name)
            if m and m.group(1) and m.group(1).isdigit():
                episode = int(m.group(1))
                if 1 <= episode <= 10000:
                    metadata["episode"] = episode
                    logger.info(
                        f"应用 LLM 学习规则: '{path.name}' -> episode={episode}"
                    )
        except Exception as e:
            logger.debug(f"应用 LLM 学习规则失败: {e}")
        return metadata

    def _build_llm_parse_cache_key(self, filename: str, show_name: str) -> tuple:
        """构造 LLM 解析缓存键：父目录名 + 原始剧名（不含具体文件名）

        同一目录下的多集（如 "剧名（2026）/01.mp4"、"剧名（2026）/02.mp4"）剧名相同、
        只有集数不同，缓存键必须排除文件名，否则每集都会重复请求 LLM。
        """
        try:
            parent = Path(str(filename)).parent.name or ""
        except Exception:
            parent = ""
        return (parent, (show_name or "").lower().strip())

    def _parse_filename_with_cache(
        self, filename: str, cache_key: tuple
    ) -> Optional[Dict]:
        """带缓存与并发合并（single-flight）的 LLM 文件名解析

        - 命中缓存直接返回，不再请求 LLM
        - 未命中时首个请求作为 leader 真正调用 LLM，同 key 的并发请求等待并复用其结果
        - 只缓存剧名级字段；episode/season 与具体文件相关（每集可能不同），
          跨集复用会导致集数错乱，因此写入缓存前置空（集数由 GuessIt/正则解析负责）
        """
        with self._llm_cache_lock:
            cached = self._llm_parse_cache.get(cache_key)
            if cached is not None:
                logger.info(f"LLM 解析缓存命中: {cache_key}，跳过 LLM 调用")
                return dict(cached)
            existing = self._llm_inflight.get(cache_key)
            event: threading.Event
            if existing is not None:
                event = existing
                is_leader = False
            else:
                event = threading.Event()
                self._llm_inflight[cache_key] = event
                is_leader = True

        if not is_leader:
            logger.info(f"LLM 解析已有同类请求在途，等待其结果: {cache_key}")
            if not event.wait(timeout=self._llm_wait_timeout):
                logger.warning(f"LLM 解析等待同类请求超时: {cache_key}")
                return None
            with self._llm_cache_lock:
                cached = self._llm_parse_cache.get(cache_key)
            if cached is None:
                logger.info(f"LLM 同类请求未产出可用结果: {cache_key}")
                return None
            logger.info(f"LLM 解析复用并发请求结果: {cache_key}")
            return dict(cached)

        translator = self.llm_translator
        if translator is None:
            with self._llm_cache_lock:
                self._llm_inflight.pop(cache_key, None)
            event.set()
            return None

        # 只有真正要发请求的 leader 才占用并发槽；等待者不占槽，
        # 避免 max_concurrent 较小时等待方把槽位占满、后续文件被直接跳过
        if not self._llm_semaphore.acquire(timeout=self._llm_wait_timeout):
            logger.warning("LLM 并发已达上限，放弃本次解析并唤醒等待者")
            with self._llm_cache_lock:
                self._llm_inflight.pop(cache_key, None)
            event.set()
            return None

        try:
            result = translator.parse_filename(filename)
        except Exception:
            # 异常交由调用方处理，但必须唤醒等待者，避免死等
            with self._llm_cache_lock:
                self._llm_inflight.pop(cache_key, None)
            event.set()
            raise
        finally:
            self._llm_semaphore.release()

        if result:
            cacheable = dict(result)
            # 集数/季数与具体文件相关，不得跨集复用（剧名/年份/类型才是目录级信息）
            cacheable["episode"] = None
            cacheable["season"] = None
            with self._llm_cache_lock:
                self._llm_parse_cache[cache_key] = cacheable
            logger.info(
                f"LLM 解析结果已缓存: {cache_key} -> show_name="
                f"'{cacheable.get('show_name')}'"
            )
        else:
            logger.debug(f"LLM 解析无结果，不写入缓存: {cache_key}")

        with self._llm_cache_lock:
            self._llm_inflight.pop(cache_key, None)
        event.set()
        return result

    @staticmethod
    def _apply_tmdb_taxonomy_to_metadata(metadata: Dict, details: Dict) -> None:
        """把 TMDB details 里的关键词标签/合集/评分人数带进 metadata。

        emya 入库时据此写 video_tag / video_collection / video_rating。
        """
        if not isinstance(metadata, dict) or not isinstance(details, dict):
            return

        raw_kw = details.get("keywords")
        if isinstance(raw_kw, dict):
            kw_list = raw_kw.get("keywords")
            if kw_list is None:
                kw_list = raw_kw.get("results")
        elif isinstance(raw_kw, list):
            kw_list = raw_kw
        else:
            kw_list = None

        if kw_list is not None:
            keywords = []
            for item in kw_list:
                if isinstance(item, dict):
                    name = str(item.get("name") or "").strip()
                    if name:
                        keywords.append({"id": item.get("id"), "name": name})
                elif isinstance(item, str) and item.strip():
                    keywords.append({"name": item.strip()})
            metadata["keywords"] = keywords

        if "belongs_to_collection" in details:
            col = details.get("belongs_to_collection")
            metadata["belongs_to_collection"] = col if isinstance(col, dict) else None
        if details.get("vote_count") is not None:
            metadata["vote_count"] = details.get("vote_count", 0)

    def _save_to_tmdb_cache(
        self, metadata: Dict, search_alias: Optional[str] = None
    ) -> None:
        """
        将元数据保存到 TMDB 缓存，供同一剧集的其他集数使用

        Args:
            metadata: 已获取完整元数据的字典
            search_alias: 本次识别实际使用的原始搜索名（如 LLM 兜底前的文件名剧名）。
                纠正后的名字与原始名不同时必须登记别名，否则同目录下一集
                仍会用原始名查找而缓存 miss，导致每集重复走 LLM 兜底
        """
        show_name = metadata.get("show_name") or metadata.get("title", "")
        tmdb_id = metadata.get("tmdb_id")
        media_type = metadata.get("media_type", "")
        year = metadata.get("year", "")

        if not show_name or not tmdb_id:
            return

        # 只保存基础信息，不保存集数等变化的信息（多个缓存键共用）
        cache_data = {}
        for key in [
            "show_name",
            "title",
            "year",
            "tmdb_id",
            "genres",
            "origin_country",
            "original_name",
            "poster_path",
            "backdrop_path",
            "networks",
            "number_of_seasons",
            "number_of_episodes",
            "first_air_date",
            "last_air_date",
            "status",
            "original_language",
            "overview",
            "rating",
            "vote_count",
            "keywords",
            "belongs_to_collection",
            "media_type",
        ]:
            if key in metadata:
                cache_data[key] = metadata[key]

        # 保存 name -> tmdb_id 映射（含 media_type 防同名电影/剧集污染，
        # 含年份防同名不同版本污染，见 _name_id_cache_key）
        cache_year = metadata.get("year")
        name_key = self._name_id_cache_key(show_name, media_type, cache_year)
        if name_key and name_key not in self._tmdb_name_to_id:
            self._tmdb_name_to_id[name_key] = tmdb_id
            logger.debug(
                f"TMDB 缓存: 保存名称映射 {show_name} ({cache_year}) -> TMDB ID {tmdb_id}"
            )
        # 无年份兜底键：只在「文件与目录都抽不到年份」时才会被读到
        no_year_key = self._name_id_cache_key(show_name, media_type, None)
        if no_year_key and no_year_key not in self._tmdb_name_to_id:
            self._tmdb_name_to_id[no_year_key] = tmdb_id

        # 保存完整元数据缓存（含 media_type 防跨类型污染）
        cache_key = f"tmdb_{tmdb_id}_{media_type}"
        if cache_key not in self._tmdb_cache:
            self._tmdb_cache[cache_key] = cache_data
            logger.info(f"TMDB 缓存: 保存元数据 {show_name} (TMDB ID: {tmdb_id})")

        # 同时保存名称键的缓存
        name_cache_key = f"{show_name}_{year}_{media_type}".lower().strip()
        if name_cache_key and name_cache_key not in self._tmdb_cache:
            self._tmdb_cache[name_cache_key] = dict(cache_data)
            logger.debug(f"TMDB 缓存: 保存名称键缓存 {name_cache_key}")

        # 登记搜索别名：让下一集用「未纠正的原始名」也能直接命中缓存
        alias = str(search_alias or "").strip()
        if alias and alias.lower().strip() != str(show_name).lower().strip():
            alias_name_key = self._name_id_cache_key(alias, media_type, cache_year)
            if alias_name_key and alias_name_key not in self._tmdb_name_to_id:
                self._tmdb_name_to_id[alias_name_key] = tmdb_id
                logger.debug(
                    f"TMDB 缓存: 保存搜索别名映射 {alias} ({cache_year}) -> TMDB ID {tmdb_id}"
                )
            alias_no_year_key = self._name_id_cache_key(alias, media_type, None)
            if alias_no_year_key and alias_no_year_key not in self._tmdb_name_to_id:
                self._tmdb_name_to_id[alias_no_year_key] = tmdb_id
            alias_cache_key = f"{alias}_{year}_{media_type}".lower().strip()
            if alias_cache_key not in self._tmdb_cache:
                self._tmdb_cache[alias_cache_key] = dict(cache_data)
                logger.debug(f"TMDB 缓存: 保存别名键缓存 {alias_cache_key}")

    @staticmethod
    def _name_id_cache_key(
        show_name: str,
        media_type: Optional[str],
        year: Optional[Union[str, int]] = None,
    ) -> str:
        """构造 show_name -> tmdb_id 名称缓存的键（带年份）。

        ⚙ **必须带年份**：同名不同版本在 TMDB 极常见（射雕英雄传 1983/1994/
        2003/2008/2017/2024 各有独立条目），旧键只有「名称_类型」，识别过一次
        2017 版之后，2003 版的每一集都会直接命中缓存、被链到 2017 条目
        （每年重制/翻拍的剧必中）。集数容量校验也救不了——各版本集数都装得下。
        年份未知（文件与目录都没有年份证据）时不带年份后缀，只在「文件本身
        没有年份证据」时才查询，避免有年份的版本被无年份项污染。
        """
        name = (show_name or "").lower().strip()
        if not name:
            return ""
        year_str = ""
        if year is not None:
            year_match = re.search(r"(?:19|20)\d{2}", str(year))
            if year_match:
                year_str = year_match.group(0)
        return f"{name}_{media_type or ''}_{year_str}"

    def _search_tmdb_by_type(
        self,
        search_term: str,
        media_type_hint: Optional[str],
        confidence: float,
        year: Optional[str] = None,
        language: str = "zh-CN",
    ) -> List[Dict]:
        """
        根据置信度决定 TMDB 搜索策略，避免电影和电视剧结果混合

        Args:
            search_term: 搜索关键词
            media_type_hint: 媒体类型提示 (tv, movie)
            confidence: media_type 的置信度 (0.0-1.0)
            year: 年份（可选）
            language: 搜索语言

        Returns:
            搜索结果列表
        """
        results = []

        # 策略 1: 高置信度 (>= 0.7) - 只搜索指定类型
        if confidence >= 0.7 and media_type_hint:
            logger.info(
                f"高置信度搜索 (confidence={confidence:.2f}): 仅搜索 {media_type_hint} 类型"
            )
            results = self._search_with_language(
                search_term, media_type_hint, year, language
            )

        # 策略 2: 中等置信度 (0.4-0.7) - multi 搜索，优先指定类型
        elif 0.4 <= confidence < 0.7 and media_type_hint:
            logger.info(
                f"中等置信度搜索 (confidence={confidence:.2f}): "
                f"multi 搜索（分页），优先 {media_type_hint} 类型"
            )
            multi_results = self.tmdb_client.search_all_pages(
                "search_multi",
                search_term,
                max_pages=self.max_search_pages,
                year=year,
                language=language,
            )

            if multi_results:
                # 分离不同类型的结果
                type_matched = [
                    r for r in multi_results if r.get("media_type") == media_type_hint
                ]
                other_types = [
                    r for r in multi_results if r.get("media_type") != media_type_hint
                ]

                # 指定类型结果排在前面
                results = type_matched + other_types
                logger.info(
                    f"multi 搜索结果: {media_type_hint}类型 {len(type_matched)} 个, "
                    f"其他类型 {len(other_types)} 个"
                )
            else:
                # multi 失败，回退到指定类型搜索
                logger.warning("multi 搜索失败，回退到指定类型搜索")
                results = self._search_with_language(
                    search_term, media_type_hint, year, language
                )

        # 策略 3: 低置信度 (< 0.4) - multi 搜索，不过滤
        else:
            logger.info(
                f"低置信度搜索 (confidence={confidence:.2f}): multi 搜索（分页），不过滤类型"
            )
            multi_results = self.tmdb_client.search_all_pages(
                "search_multi",
                search_term,
                max_pages=self.max_search_pages,
                year=year,
                language=language,
            )

            if multi_results:
                # search_multi 不支持 year 参数（TMDB API 限制），结果会是全
                # 年份噪音——文件带明确年份而结果无该年份（±3 容差）条目时
                # 视为噪音：如 "映像 (1975)" 的 multi 96 条全是 2013-2024
                # 无关条目（真正条目 The Image (1975)/67018 需网页或英文名才能
                # 命中），此时应继续降级触发 web fallback/备选策略，而不是
                # 把噪音当结果导致年份守卫拒绝后直接失败
                if year:
                    _y = str(year)[:4]
                    _years = {str(int(_y) + d) for d in range(-3, 4)}
                    _yr_ok = [
                        r
                        for r in multi_results
                        if str(r.get("release_date") or r.get("first_air_date") or "")[
                            :4
                        ]
                        in _years
                    ]
                    if not _yr_ok:
                        logger.warning(
                            f"multi 结果 {len(multi_results)} 条无文件年份 "
                            f"{_y} 匹配，视为噪音，继续降级"
                        )
                        multi_results = None
            if multi_results:
                results = multi_results
                logger.info(f"multi 搜索返回 {len(results)} 个结果（未过滤类型）")
            elif year:
                # multi 判噪音（无年份匹配）后不再分别搜索 TV/Movie：
                # 分别搜索同样是无年份匹配的噪音（如 "映像 (1975)" 的
                # tv 46 条 + movie 96 条全是子串命中的无关条目），只会挡住
                # 后续 web fallback/备选策略；直接返回空让主流程降级
                logger.warning(
                    f"multi 结果判噪音，跳过分别搜索，交由 web fallback/备选策略"
                )
                results = []
            else:
                # multi 失败，分别搜索但明确标记为混合结果
                logger.warning("multi 搜索失败，分别搜索 TV 和 Movie（结果将混合）")
                tv_results = self._search_with_language(
                    search_term, "tv", year, language
                )
                movie_results = self._search_with_language(
                    search_term, "movie", year, language
                )
                # 混合结果，但记录警告
                results = tv_results + movie_results
                if tv_results and movie_results:
                    logger.warning(
                        f"类型不确定且结果混合: TV {len(tv_results)} 个, "
                        f"Movie {len(movie_results)} 个，后续需严格过滤"
                    )

        return results

    def _enrich_with_tmdb(self, metadata: Dict) -> Dict:
        """使用TMDB API丰富元数据信息，获取更完整的视频详情"""
        # 确保metadata是字典类型
        if not isinstance(metadata, dict):
            logger.error("元数据不是字典类型，直接返回")
            return {}

        # 初始化 best_match，防止在未定义时被引用
        best_match = None

        try:
            # ========== 缓存检查 ==========
            # 检查是否已有缓存（同一剧集的元数据）
            show_name = metadata.get("show_name") or metadata.get("title") or ""
            # 记录进入本函数时的原始剧名，识别成功后用于登记「搜索别名」：
            # LLM 兜底/父目录名搜索会把剧名纠正成 TMDB 收录名，不登记别名则
            # 同目录下一集仍按原始名查找缓存，永远 miss 并重复走 LLM 兜底
            entry_show_name = show_name
            existing_tmdb_id = metadata.get("tmdb_id")
            media_type = metadata.get("media_type", "")
            year = metadata.get("year", "")
            # 记录入口目录年份：识别过程中 year 会被 TMDB 首播年份覆盖，
            # 反推季号必须用「目录年份」（某季的播出年份）而不是首播年份
            entry_year = year

            # 构建缓存键：优先使用 tmdb_id，否则使用 show_name + year + media_type
            cache_key = None
            if existing_tmdb_id:
                cache_key = f"tmdb_{existing_tmdb_id}_{media_type}"
            elif show_name:
                cache_key = f"{show_name}_{year}_{media_type}".lower().strip()

            # 检查缓存命中
            # 用 get 原子读取：contains + getitem 之间可能被其他线程的 LRU 淘汰打断
            # （原 dict 无淘汰不会出现，线程安全 LRU 下必须单次原子访问）
            cached_metadata = self._tmdb_cache.get(cache_key) if cache_key else None
            if cached_metadata is not None:
                cached_metadata = cached_metadata.copy()

                # 验证缓存的 media_type 是否匹配当前请求
                cached_type = cached_metadata.get("media_type")
                if media_type and cached_type and cached_type != media_type:
                    logger.warning(
                        f"缓存类型不匹配：缓存={cached_type}, 请求={media_type}，"
                        f"跳过缓存，重新查询"
                    )
                    # 不使用缓存，继续后续的 TMDB 查询流程
                else:
                    logger.info(f"TMDB 缓存命中: {cache_key}，跳过 TMDB 查询")
                    # 保留当前文件的特定信息（集数、质量标签等），只使用缓存的基础信息
                    for key in [
                        "show_name",
                        "title",
                        "year",
                        "tmdb_id",
                        "genres",
                        "origin_country",
                        "original_name",
                        "poster_path",
                        "backdrop_path",
                        "networks",
                        "number_of_seasons",
                        "number_of_episodes",
                        "first_air_date",
                        "last_air_date",
                        "status",
                        "original_language",
                        "overview",
                        "rating",
                        "vote_count",
                        "keywords",
                        "belongs_to_collection",
                    ]:
                        if key in cached_metadata:
                            metadata[key] = cached_metadata[key]
                    # 恢复当前文件的质量标签
                    metadata["quality_tags"] = metadata.get("quality_tags", "")
                    metadata["release_group"] = metadata.get("release_group", "")
                    # 与完整识别路径保持一致：有集数无季数时默认第 1 季
                    # （否则同目录内「首个文件走完整搜索、后续命中缓存」会因 season 不一致
                    #   而被分到不同的季目录）
                    self._ensure_season(metadata, entry_year)
                    return metadata

            # 检查是否已有 name -> tmdb_id 的映射（用于同一剧集不同集数，含 media_type 防污染）
            # ⚙ 紧凑续集形态（movie + episode 无 season，如 "蜘蛛侠3.mkv" 的 L3
            # 把续集号吃掉成 episode）不信任名称缓存：上一部《蜘蛛侠》(2002, 557)
            # 的映射会串味到这一部，跳过缓存让搜索路径（含续集号合并）重新裁决
            _compact_sequel_form = (
                media_type == "movie"
                and metadata.get("episode") is not None
                and not metadata.get("season")
            )
            # ⚙ 名称缓存键必须带年份：射雕英雄传 1983/1994/2003/2008/2017/2024
            # 在 TMDB 是各自独立的条目，旧键只有「名称_类型」，识别过一次
            # 2017 版后 2003 版每一集都会命中华而不实的缓存、被链到 2017 条目
            # （每年重制/翻拍的剧必中；集数容量校验也拦不住，各版集数都够）。
            # 有年份只查带年份的键；文件与目录都没年份证据时才退回无年份键。
            name_key = self._name_id_cache_key(show_name, media_type, entry_year)
            # ⚙ 已有显式 tmdb_id（文件名硬标记 {tmdbid=...} / 已锁定 ID）时
            # 不得再查名称缓存：名称缓存是「同名 -> 上一个条目」的进程级映射，
            # 先识别过《人生七年10》(335326) 后，带 {tmdbid=32350;type=tv}
            # 的文件会被名称缓存覆写成 335326，返回错误标题（即使
            # locked_snapshot 最后把 tmdb_id 还原成 32350，标题/年份已污染）
            cached_tmdb_id = (
                self._tmdb_name_to_id.get(name_key)
                if not existing_tmdb_id
                and show_name
                and name_key
                and not _compact_sequel_form
                else None
            )
            if cached_tmdb_id is None and not entry_year and not existing_tmdb_id:
                name_key = self._name_id_cache_key(show_name, media_type, None)
                cached_tmdb_id = (
                    self._tmdb_name_to_id.get(name_key)
                    if show_name and name_key and not _compact_sequel_form
                    else None
                )
            # 标记 id 来自「名称缓存」而非文件名硬标记（[tmdbid=…]）：
            # 缓存是进程级共享的，可能被同名不同条目的上一个文件写错
            # （大主宰 2019 条目 id=102008 只 12 集，却把大主宰年番
            # 2023（id=226045, 104 集）的 E98 全部链到它），
            # 所以缓存来源的 id 必须额外做集数容量校验（见下方
            # _entry_can_hold_episode）；硬标记是用户显式锁定，不插手
            _id_from_name_cache = False
            if cached_tmdb_id is not None:
                logger.info(
                    f"TMDB 名称缓存命中: {show_name} -> TMDB ID {cached_tmdb_id}"
                )
                # 使用缓存的 tmdb_id 直接获取详情
                metadata["tmdb_id"] = cached_tmdb_id
                existing_tmdb_id = cached_tmdb_id
                _id_from_name_cache = True

            logger.info(f"开始TMDB搜索: metadata={metadata}")
            # 保存原始的quality_tags和release_group，避免被覆盖
            original_quality_tags = metadata.get("quality_tags", "")
            original_release_group = metadata.get("release_group", "")

            # 注意：existing_tmdb_id 已在上面缓存检查时定义，这里不再重复声明
            # 如果通过名称缓存获取到了 tmdb_id，直接使用
            if existing_tmdb_id and not metadata.get("tmdb_id"):
                metadata["tmdb_id"] = existing_tmdb_id
            if existing_tmdb_id:
                logger.info(
                    f"文件名中已包含TMDB ID: {existing_tmdb_id}，直接使用该ID获取元数据"
                )
                media_type_hint = metadata.get("media_type", metadata.get("type", ""))

                try:
                    if not self.tmdb_client:
                        raise ValueError("TMDB 客户端未初始化，无法按 ID 获取详情")
                    tmdb_id_int = int(existing_tmdb_id)
                    # tmdbid 标记文件只带 id 不带类型：当前类型取不到详情（404/None）时
                    # 跨类型回退并修正 media_type。如 [tmdbid-585241] 实为 movie
                    # （容祖儿 Perfect 10 黄金十年演唱会），解析误判 tv 时 tv/585241
                    # → 404，应回退 movie/585241 并修正类型
                    if media_type_hint == "tv":
                        details = self.tmdb_client.get_tv_details(
                            tmdb_id_int, language="zh-CN"
                        )
                        if not (details and details.get("name")):
                            _alt_details = self.tmdb_client.get_movie_details(
                                tmdb_id_int, language="zh-CN"
                            )
                            if (
                                _alt_details
                                and _alt_details.get("title")
                                # ⚙ 跨类型回退必须验证标题相关性：tv 404 时
                                # movie 回退可能是无关条目（[tmdbid-318051]
                                # 实为电影 Homero Manzi，与剧名不符）。
                                # 标题无关 → 不采纳，落入下方「清除坏 ID」。
                                and _alt_title_related(
                                    metadata.get("show_name") or "",
                                    _alt_details.get("title") or "",
                                    _alt_details.get("original_title") or "",
                                )
                            ):
                                details = _alt_details
                                media_type_hint = "movie"
                                metadata["media_type"] = "movie"
                                logger.warning(
                                    f"TMDB ID {tmdb_id_int} tv 详情不存在，"
                                    f"回退 movie (标题相关): "
                                    f"{_alt_details.get('title')}"
                                )
                            else:
                                # 回退标题与剧名无关：坏/陈旧 tmdbid
                                # （[tmdbid-318051] 实为电影 Homero Manzi），
                                # 不得把无关条目硬当识别结果
                                logger.warning(
                                    f"TMDB ID {tmdb_id_int} tv 详情不存在，"
                                    f"movie 回退标题"
                                    f" {(_alt_details or {}).get('title')!r} "
                                    f"与剧名 {metadata.get('show_name')!r} 无关，"
                                    f"判坏 ID，交由搜索路径"
                                )
                    else:
                        details = self.tmdb_client.get_movie_details(
                            tmdb_id_int, language="zh-CN"
                        )
                        if not (details and details.get("title")):
                            _alt_details = self.tmdb_client.get_tv_details(
                                tmdb_id_int, language="zh-CN"
                            )
                            if (
                                _alt_details
                                and _alt_details.get("name")
                                and _alt_title_related(
                                    metadata.get("show_name") or "",
                                    _alt_details.get("name") or "",
                                    _alt_details.get("original_name") or "",
                                )
                            ):
                                details = _alt_details
                                media_type_hint = "tv"
                                metadata["media_type"] = "tv"
                                logger.warning(
                                    f"TMDB ID {tmdb_id_int} movie 详情不存在，"
                                    f"回退 tv (标题相关): "
                                    f"{_alt_details.get('name')}"
                                )
                            else:
                                logger.warning(
                                    f"TMDB ID {tmdb_id_int} movie 详情不存在，"
                                    f"tv 回退标题"
                                    f" {(_alt_details or {}).get('name')!r} "
                                    f"与剧名 {metadata.get('show_name')!r} 无关，"
                                    f"判坏 ID，交由搜索路径"
                                )
                    # 跨类型探测后 movie/tv 详情都不存在：坏 tmdbid
                    # （如 [tmdbid-1601810] 是无效 ID）清除，避免搜索失败后
                    # 残留错误 ID 影响下游分类/路径 {tmdbid=xxx}
                    if not details:
                        metadata.pop("tmdb_id", None)
                        logger.warning(
                            f"TMDB ID {tmdb_id_int} movie/tv 详情均不存在，"
                            f"清除坏 ID"
                        )
                    # ⚙ 名称缓存来源的 id 必须验证「集数容量」硬约束：
                    # 同名不同条目在 TMDB 极常见（大主宰 2019 id=102008 仅
                    # 12 集 / 大主宰年番 2023 id=226045 共 104 集），进程级名称
                    # 缓存一旦被前者污染，后续每一集都会被链到容量不足的条目，
                    # 还把目录年份覆盖成首播年份。集号是硬约束（同
                    # _filter_candidates_by_episode_capacity）：容量已知且装不下
                    # 文件集号 → 缓存项判污，清除后回落搜索重新裁决。
                    # 容量未知（TMDB 未更新/在播剧只收录少量集）不拦，与既有策略一致。
                    if (
                        _id_from_name_cache
                        and details
                        and media_type_hint == "tv"
                        and self._entry_can_hold_episode(tmdb_id_int, metadata) is False
                    ):
                        logger.warning(
                            f"名称缓存项 '{show_name}' -> TMDB ID {tmdb_id_int}"
                            f" 集数容量装不下文件 E{metadata.get('episode')}"
                            f"（{details.get('name')!r}），判缓存污染，"
                            f"丢弃该缓存项并回落搜索"
                        )
                        self._tmdb_name_to_id.pop(name_key, None)
                        metadata.pop("tmdb_id", None)
                        details = None
                    if media_type_hint == "tv":
                        if details and details.get("name"):
                            logger.info(
                                f"成功获取TV剧集详情: {details.get('name', '')}"
                            )
                            # 构造搜索结果格式，直接跳到元数据丰富部分
                            best_match = {
                                "id": tmdb_id_int,
                                "name": details.get("name", ""),
                                "original_name": details.get("original_name", ""),
                                "first_air_date": details.get("first_air_date", ""),
                                "overview": details.get("overview", ""),
                                "poster_path": details.get("poster_path", ""),
                                "backdrop_path": details.get("backdrop_path", ""),
                                "vote_average": details.get("vote_average", 0),
                                "vote_count": details.get("vote_count", 0),
                                "popularity": details.get("popularity", 0),
                                "genre_ids": details.get("genre_ids", []),
                                "origin_country": details.get("origin_country", []),
                                "original_language": details.get(
                                    "original_language", ""
                                ),
                                "media_type": "tv",
                            }
                            # 保存 genre_ids 用于判断动画类型
                            metadata["genre_ids"] = best_match.get("genre_ids", [])

                            # 跳过搜索，直接进入元数据丰富部分
                            # 使用专门的API获取更详细的信息，优先使用中文
                            # 先尝试获取中文详细信息
                            if not details or not (
                                details.get("name") or details.get("overview")
                            ):
                                details = self.tmdb_client.get_tv_details(
                                    tmdb_id_int, language="en-US"
                                )
                                if details:
                                    logger.info("中文电视剧信息不完整，使用英文信息")

                            # 保存原始标题
                            original_name = metadata.get("show_name")
                            metadata["original_show_name"] = original_name
                            # 丰富元数据，优先使用中文标题
                            metadata["show_name"] = details.get("name", original_name)
                            metadata["overview"] = details.get("overview", "")
                            metadata["rating"] = details.get("vote_average", 0)
                            metadata["genres"] = [
                                genre["name"] for genre in details.get("genres", [])
                            ]
                            self._apply_tmdb_taxonomy_to_metadata(metadata, details)
                            metadata["original_name"] = details.get("original_name", "")
                            metadata["original_language"] = details.get(
                                "original_language", ""
                            )
                            metadata["adult"] = details.get("adult", False)
                            metadata["origin_country"] = details.get(
                                "origin_country", []
                            )
                            metadata["first_air_date"] = details.get(
                                "first_air_date", ""
                            )
                            metadata["last_air_date"] = details.get("last_air_date", "")
                            metadata["status"] = details.get("status", "")
                            metadata["number_of_seasons"] = details.get(
                                "number_of_seasons", 0
                            )
                            metadata["number_of_episodes"] = details.get(
                                "number_of_episodes", 0
                            )
                            metadata["tmdb_id"] = best_match["id"]

                            # 提取年份
                            if details.get("first_air_date"):
                                metadata["year"] = details["first_air_date"].split("-")[
                                    0
                                ]
                            elif (
                                "first_air_date" in best_match
                                and best_match["first_air_date"]
                            ):
                                metadata["year"] = best_match["first_air_date"].split(
                                    "-"
                                )[0]

                            # 保存图片路径
                            metadata["poster_path"] = details.get("poster_path", "")
                            metadata["backdrop_path"] = details.get("backdrop_path", "")

                            # 获取演职人员信息
                            credits = self.tmdb_client.get_tv_credits(best_match["id"])
                            if credits:
                                metadata["cast"] = [
                                    {
                                        "id": actor.get("id"),
                                        "name": actor["name"],
                                        "character": actor.get("character", ""),
                                        "profile_path": actor.get("profile_path", ""),
                                    }
                                    for actor in credits.get("cast", [])[:10]
                                ]
                                metadata["crew"] = [
                                    {"id": crew.get("id"), "name": crew["name"], "job": crew.get("job", "")}
                                    for crew in credits.get("crew", [])
                                    if crew.get("job")
                                    in ["Director", "Writer", "Creator"]
                                ][:5]

                            # 获取网络信息
                            if "networks" in details:
                                metadata["networks"] = [
                                    network["name"] for network in details["networks"]
                                ]

                            # 恢复原始的quality_tags和release_group
                            metadata["quality_tags"] = original_quality_tags
                            metadata["release_group"] = original_release_group
                            # 与完整识别路径保持一致：有集数无季数时默认第 1 季
                            # （本分支是 name_key/已有 tmdb_id 的快速路径，
                            #   不走主流程末尾的 season 兜底，漏则同季多集 season 不一致）
                            self._ensure_season(metadata, entry_year)

                            # 保存到缓存
                            self._save_to_tmdb_cache(
                                metadata, search_alias=entry_show_name
                            )

                            logger.info(
                                f"使用TMDB ID成功丰富元数据: show_name={metadata.get('show_name')}, year={metadata.get('year')}"
                            )
                            return metadata
                    else:
                        # details 已由上面的跨类型探测层获取（movie 或回退后的 tv）
                        if details and details.get("title"):
                            logger.info(f"成功获取电影详情: {details.get('title', '')}")
                            # 简单 tmdbid 格式（[tmdbid=123]）只锁 id 不锁类型，
                            # 这里 movie 详情取到后必须回填 media_type，否则
                            # 返回时类型仍为 None 被当成"未知"
                            metadata["media_type"] = "movie"
                            # 构造搜索结果格式，直接跳到元数据丰富部分
                            best_match = {
                                "id": tmdb_id_int,
                                "title": details.get("title", ""),
                                "original_title": details.get("original_title", ""),
                                "release_date": details.get("release_date", ""),
                                "overview": details.get("overview", ""),
                                "poster_path": details.get("poster_path", ""),
                                "backdrop_path": details.get("backdrop_path", ""),
                                "vote_average": details.get("vote_average", 0),
                                "vote_count": details.get("vote_count", 0),
                                "popularity": details.get("popularity", 0),
                                "genre_ids": details.get("genre_ids", []),
                                "original_language": details.get(
                                    "original_language", ""
                                ),
                                "media_type": "movie",
                            }
                            # 保存 genre_ids 用于判断动画类型
                            metadata["genre_ids"] = best_match.get("genre_ids", [])

                            # 跳过搜索，直接进入元数据丰富部分
                            # 先尝试获取中文详细信息
                            if not details or not (
                                details.get("title") or details.get("overview")
                            ):
                                details = self.tmdb_client.get_movie_details(
                                    tmdb_id_int, language="en-US"
                                )
                                if details:
                                    logger.info("中文电影信息不完整，使用英文信息")

                            # 保存原始标题
                            original_name = metadata.get("title")
                            metadata["original_show_name"] = original_name
                            # 丰富元数据，优先使用中文标题
                            metadata["title"] = details.get("title", original_name)
                            metadata["show_name"] = details.get("title", original_name)
                            metadata["overview"] = details.get("overview", "")
                            metadata["rating"] = details.get("vote_average", 0)
                            metadata["genres"] = [
                                genre["name"] for genre in details.get("genres", [])
                            ]
                            self._apply_tmdb_taxonomy_to_metadata(metadata, details)
                            metadata["original_title"] = details.get(
                                "original_title", ""
                            )
                            metadata["original_language"] = details.get(
                                "original_language", ""
                            )
                            metadata["adult"] = details.get("adult", False)
                            metadata["release_date"] = details.get("release_date", "")
                            metadata["runtime"] = details.get("runtime", 0)
                            metadata["status"] = details.get("status", "")
                            metadata["tmdb_id"] = best_match["id"]

                            # 提取年份
                            if details.get("release_date"):
                                metadata["year"] = details["release_date"].split("-")[0]
                            elif (
                                "release_date" in best_match
                                and best_match["release_date"]
                            ):
                                metadata["year"] = best_match["release_date"].split(
                                    "-"
                                )[0]

                            # 保存图片路径
                            metadata["poster_path"] = details.get("poster_path", "")
                            metadata["backdrop_path"] = details.get("backdrop_path", "")

                            # 获取演职人员信息
                            credits = self.tmdb_client.get_movie_credits(
                                best_match["id"]
                            )
                            if credits:
                                metadata["cast"] = [
                                    {
                                        "id": actor.get("id"),
                                        "name": actor["name"],
                                        "character": actor.get("character", ""),
                                        "profile_path": actor.get("profile_path", ""),
                                    }
                                    for actor in credits.get("cast", [])[:10]
                                ]
                                metadata["crew"] = [
                                    {"id": crew.get("id"), "name": crew["name"], "job": crew.get("job", "")}
                                    for crew in credits.get("crew", [])
                                    if crew.get("job")
                                    in ["Director", "Writer", "Creator"]
                                ][:5]

                            # 恢复原始的quality_tags和release_group
                            metadata["quality_tags"] = original_quality_tags
                            metadata["release_group"] = original_release_group
                            # 与完整识别路径保持一致：有集数无季数时默认第 1 季
                            self._ensure_season(metadata, entry_year)

                            # 保存到缓存
                            self._save_to_tmdb_cache(
                                metadata, search_alias=entry_show_name
                            )

                            logger.info(
                                f"使用TMDB ID成功丰富元数据: title={metadata.get('title')}, year={metadata.get('year')}"
                            )
                            return metadata
                except Exception as e:
                    logger.warning(
                        f"使用TMDB ID {existing_tmdb_id} 获取元数据失败: {e}，将使用搜索方式"
                    )

            # 如果没有 tmdb_id 或获取失败，则使用搜索方式
            # 优先使用show_name搜索，否则使用title，确保搜索词存在
            search_term = metadata.get("show_name", metadata.get("title", ""))
            if not search_term:
                logger.warning("搜索词为空，无法进行TMDB搜索")
                # 确保返回的metadata包含必要字段
                metadata.setdefault("quality_tags", original_quality_tags)
                metadata.setdefault("year", "")
                metadata.setdefault("tmdb_id", "")
                metadata.pop("parent_show_name", None)
                return metadata

            # 准备优化后的搜索词
            prepared_search_term = self._prepare_search_term(search_term)
            logger.info(
                f"搜索TMDB: 原始搜索词='{search_term}', 优化后搜索词='{prepared_search_term}'"
            )
            logger.info(
                f"搜索TMDB: 原始搜索词长度={len(search_term)}, 优化后搜索词长度={len(prepared_search_term)}"
            )

            # 搜索匹配的视频信息
            # 首先尝试明确的类型搜索
            media_type_hint = metadata.get("media_type", metadata.get("type", ""))
            # 续集号合并标记：合并发生时，精确匹配优先用合并后的完整标题
            # （蜘蛛侠3）再退到优化搜索词（蜘蛛侠），见下方检查处
            _sequel_merged_term = None
            # 电影续集号修复：GuessIt 会把 "The.Amazing.Spider-Man.2.2014…" 里的
            # 数字 2 解析成 season（电影不该有季），导致 show_name 丢失续集号、
            # 搜索“第一部标题”而误识别成第一部。电影有 season 时视为续集号，
            # 合并回搜索词（如 "The Amazing Spider Man 2"）再搜。
            if (
                media_type_hint == "movie"
                and metadata.get("season")
                and not metadata.get("episode")
            ):
                sequel_num = str(metadata["season"]).split("-")[0].strip()
                if (
                    sequel_num.isdigit()
                    and search_term
                    and not search_term.rstrip().endswith(sequel_num)
                ):
                    search_term = f"{search_term.strip()} {sequel_num}".strip()
                    _sequel_merged_term = search_term
                    logger.info(
                        f"电影续集号合并回搜索词: "
                        f"'{metadata.get('show_name')}' -> '{search_term}'"
                    )
            # 电影紧凑续集号修复：中文紧凑形态 "蜘蛛侠3.mkv" 的续集号 3 被
            # L3 解析成 episode（电影不该有集），搜索词只剩 "蜘蛛侠"，精确
            # 匹配按人气选中第一部《蜘蛛侠》(2002) 而非《蜘蛛侠3》。电影有
            # episode 而无 season 时视为续集号，合并回搜索词（蜘蛛侠3），
            # 让精确匹配（含主搜索词的候选）能选中完整标题；无同名续集时
            # （如 "入青云01" 实为剧集）精确匹配自然落空，不影响后续流程
            if (
                media_type_hint == "movie"
                and metadata.get("episode")
                and not metadata.get("season")
            ):
                sequel_num = str(metadata["episode"]).split("-")[0].strip()
                if (
                    sequel_num.isdigit()
                    and search_term
                    and not search_term.rstrip().endswith(sequel_num)
                ):
                    _sep = "" if re.search(r"[一-鿿]", search_term) else " "
                    search_term = f"{search_term.strip()}{_sep}{sequel_num}".strip()
                    _sequel_merged_term = search_term
                    logger.info(
                        f"电影紧凑续集号合并回搜索词: "
                        f"'{metadata.get('show_name')}' -> '{search_term}'"
                    )
            year = metadata.get("year")

            # 安全处理年份参数
            year_int = None
            if year:
                try:
                    year_int = int(year)
                    from datetime import datetime

                    current_year = datetime.now().year
                    # 检查年份是否在未来（当前年份+1，因为有些文件可能包含下一年的预告）
                    if year_int > current_year + 1:
                        logger.warning(
                            f"检测到未来年份 '{year_int}'，当前年份为 {current_year}，"
                            f"该年份可能无效，将不使用年份过滤条件"
                        )
                        year_int = None
                except (ValueError, TypeError):
                    year_int = None

            # ⚙ 季年份加分的目标季：文件无显式季标记时（裸集号 native 默认补
            # season=1，见 _has_explicit_season），默认季不可信——允许任意季
            # 命中目录年份。否则 "一念永恒（2026）/10 4K.mkv" 在分季
            # (331477: S4 air 2026) 与不分季 (107371: 仅 S1 air 2020) 两个
            # 同名版本间选择时，季年份 boost 都只看 S1 而得 0，纯 popularity
            # 会选错版本，后续 _infer_season_from_year 也无从反推 S04
            _boost_season_arg = metadata.get("season")
            if _boost_season_arg is not None and not self._has_explicit_season(
                metadata
            ):
                _boost_season_arg = None

            # 使用处理后的年份（过滤了无效年份）
            # 注意：对于电视剧不传年份，因为文件名中的年份可能是任意一季的播出年份，
            # 而 TMDB 的 first_air_date_year 只匹配第一季首播年份，会导致多季剧集搜不到
            # 如果搜索词是纯数字且等于年份，则搜索词本身是片名而非年份标记
            # 如 "1980.1080p.mkv" → show_name="1980", year="1980"
            # 此时 year 应作为片名搜索，不应作为年份过滤，否则退化为"最热门的1980年电影"
            _search_show_name = metadata.get("show_name", "")
            if (
                _search_show_name
                and year_int is not None
                and str(_search_show_name) == str(year_int)
                and str(_search_show_name).isdigit()
            ):
                search_year = None
                logger.info(
                    f"搜索词 '{_search_show_name}' 等于年份，视为片名，跳过年份过滤"
                )
            elif media_type_hint == "tv":
                search_year: Optional[str] = None
            else:
                search_year: Optional[str] = str(year_int) if year_int else None

            # 定义缓存键
            cache_key = (prepared_search_term, media_type_hint, search_year)

            # 繁简转换函数（在缓存检查之前定义，确保缓存命中时也能访问）
            def normalize_chinese(text):
                """标准化中文：繁体转简体"""
                if ZHCONV_AVAILABLE and text:
                    try:
                        return zhconv.convert(text, "zh-cn")
                    except Exception:
                        pass
                return text

            # 检查缓存（get 原子读取，避免 contains+getitem 间被 LRU 淘汰）
            results = self._search_cache.get(cache_key)
            if results is not None:
                logger.info(f"使用缓存的搜索结果: {cache_key}")
            else:
                # 定义语言检测函数
                def is_chinese(text):
                    """检测文本是否包含中文"""
                    return bool(re.search(r"[\u4e00-\u9fff]", text))

                # 定义完全匹配检查函数
                def has_exact_match(
                    search_results, target_term, target_year=None, return_all=False
                ):
                    if not search_results:
                        return (False, []) if return_all else (False, None)
                    # 确保search_results是列表类型
                    if isinstance(search_results, dict) and "results" in search_results:
                        search_results = search_results["results"]
                    if not isinstance(search_results, list):
                        return (False, []) if return_all else (False, None)

                    # 提前翻译目标术语，避免在循环中重复翻译
                    target_term_lower = target_term.lower()
                    # 繁简转换
                    target_term_normalized = normalize_chinese(target_term_lower)

                    # 标题归一化：连字符/下划线/点转空格、压缩空白。
                    # TMDB 收录名常带连字符（"Spider-Man"），文件名预处理后是空格
                    # （"Spider Man"），不做归一化会永远匹配不上，退化为按人气选错条目
                    def _norm_title(t):
                        # 分号也归一化：TMDB 收录名 "Steins;Gate 0" 的分号
                        # 与文件名 "Steins Gate 0" 的空格等价
                        # 全角标点转半角：TMDB 中文标题常用全角冒号
                        # （"突袭2：暴徒" vs 搜索词半角 "突袭2:暴徒"），
                        # 不转则精确匹配永不成立，退化为按人气选（可能选错同名）；
                        # 全角括号同转（"剧名（2026）" == "剧名 (2026)"）
                        t = t.translate(str.maketrans("：（）．，", ":().,"))
                        return re.sub(r"\s+", " ", re.sub(r"[-_.;]", " ", t)).strip()

                    target_term_space = _norm_title(target_term_lower)

                    all_matches = []
                    for result in search_results:
                        result_title = result.get(
                            "name", result.get("title", "")
                        ).lower()
                        original_name = result.get("original_name", "").lower()

                        # 繁简转换后的标题
                        result_title_normalized = normalize_chinese(result_title)
                        original_name_normalized = normalize_chinese(original_name)

                        # 1. 直接匹配（标题完全相同，支持繁简转换）
                        if (
                            result_title == target_term_lower
                            or original_name == target_term_lower
                            or result_title_normalized == target_term_normalized
                            or original_name_normalized == target_term_normalized
                            # 连字符/下划线/点归一化后相同："spider-man" == "spider man"
                            or _norm_title(result_title) == target_term_space
                            or _norm_title(original_name) == target_term_space
                        ):
                            # 如果没有指定目标年份，或者结果有匹配年份，则认为完全匹配
                            if not target_year:
                                if return_all:
                                    all_matches.append(result)
                                else:
                                    return True, result
                            else:
                                # 检查年份是否匹配
                                date_field = (
                                    "first_air_date"
                                    if result.get("media_type") == "tv"
                                    else "release_date"
                                )
                                result_date = result.get(date_field, "")
                                result_year = (
                                    result_date.split("-")[0] if result_date else ""
                                )
                                if result_year == str(target_year):
                                    if return_all:
                                        all_matches.append(result)
                                    else:
                                        return True, result

                    if return_all:
                        return len(all_matches) > 0, all_matches
                    return False, None

            # 检测优化后搜索词的语言
            search_term_is_chinese = is_chinese(prepared_search_term)
            logger.info(
                f"检测到优化后的搜索词 '{prepared_search_term}' 包含中文: {search_term_is_chinese}"
            )

            # 初始搜索语言选择
            primary_language = "zh-CN" if search_term_is_chinese else "en-US"
            secondary_language = "en-US" if search_term_is_chinese else "zh-CN"

            all_results = []
            unique_ids = set()
            exact_match_result = None

            # 1. 第一次搜索：精确类型+主要语言搜索
            logger.info(
                f"第一次搜索：使用优化后的搜索词 '{prepared_search_term}' 进行{primary_language}搜索"
            )
            primary_results = []

            # 使用新的置信度驱动搜索策略
            confidence = metadata.get("_media_type_confidence", 0.0)
            logger.info(
                f"第一次搜索：media_type={media_type_hint}, confidence={confidence:.2f}, "
                f"搜索词='{prepared_search_term}', 语言={primary_language}"
            )

            # 调用置信度驱动的搜索方法
            primary_results = self._search_tmdb_by_type(
                prepared_search_term,
                media_type_hint,
                confidence,
                search_year,
                primary_language,
            )

            # 打印搜索结果摘要
            if primary_results:
                logger.info(f"搜索返回 {len(primary_results)} 个结果")
                for i, result in enumerate(primary_results[:5]):  # 只打印前 5 个
                    result_type = result.get("media_type", "unknown")
                    result_title = result.get("name") or result.get("title", "N/A")
                    result_year = ""
                    if result_type == "tv":
                        result_year = (
                            result.get("first_air_date", "")[:4]
                            if result.get("first_air_date")
                            else ""
                        )
                    elif result_type == "movie":
                        result_year = (
                            result.get("release_date", "")[:4]
                            if result.get("release_date")
                            else ""
                        )
                    result_popularity = result.get("popularity", 0)
                    logger.info(
                        f"  结果 {i+1}: {result_title} ({result_type}, {result_year}, "
                        f"popularity={result_popularity})"
                    )

            # 如果第一次搜索没有结果，尝试通用搜索（分页）
            if not primary_results:
                # 高置信度时，通用搜索应保持类型限定，避免多类型搜索引入非目标类型结果
                if confidence >= 0.7 and media_type_hint:
                    logger.info(
                        f"第一次搜索无结果，高置信度({confidence:.2f})，"
                        f"跳过通用搜索，保持{media_type_hint}类型"
                    )
                else:
                    logger.info("第一次搜索无结果，尝试通用搜索（分页）...")
                    general_results = self.tmdb_client.search_all_pages(
                        "search_video_show",
                        prepared_search_term,
                        max_pages=self.max_search_pages,
                        year=search_year,
                        language=primary_language,
                    )
                    if general_results and search_year:
                        # search_video_show 同样可能忽略 year 参数
                        # （"映像 (1975)" 的 96 条全是 2013-2024 子串噪音）：
                        # 文件带年份而结果无该年份（±3）匹配时判噪音，交给后续
                        # 网页兜底/备选策略
                        _gy = str(search_year)[:4]
                        if _gy.isdigit():
                            _gyears = {str(int(_gy) + d) for d in range(-3, 4)}
                            _g_ok = [
                                r
                                for r in general_results
                                if str(
                                    r.get("release_date")
                                    or r.get("first_air_date")
                                    or ""
                                )[:4]
                                in _gyears
                            ]
                            if not _g_ok:
                                logger.warning(
                                    f"通用搜索结果 {len(general_results)} 条无文件年份 "
                                    f"{_gy} 匹配，视为噪音"
                                )
                                general_results = None
                    if general_results:
                        primary_results = general_results
                        logger.info(f"通用搜索返回 {len(primary_results)} 个结果")
                    else:
                        # 通用搜索判噪音/无结果后：触发主流程网页兜底。
                        # 中文短词在 API 索引可能匹配不到（"映像" 对应 The Image
                        # 67018 只能靠网页/英文名），且用户环境（登录+成人偏好）
                        # 网页搜索能命中 API 找不到的条目
                        if self.tmdb_client:
                            web_results = self.tmdb_client.search_web_fallback(
                                prepared_search_term,
                                language=primary_language,
                                media_type=None,
                            )
                            if web_results:
                                primary_results = web_results
                                logger.info(
                                    f"TMDB 网站搜索返回 {len(primary_results)} 个结果"
                                )

                # 通用搜索结果全是非首选类型且父目录名可用时，用父目录名搜索
                if primary_results and media_type_hint and confidence >= 0.5:
                    has_preferred_type = any(
                        r.get("media_type") == media_type_hint
                        for r in primary_results[:5]
                    )
                    if not has_preferred_type:
                        parent_fallback = metadata.get("parent_show_name", "")
                        if parent_fallback and parent_fallback != prepared_search_term:
                            logger.info(
                                f"通用搜索无{media_type_hint}类型结果，"
                                f"尝试用父目录名: '{parent_fallback}'"
                            )
                            parent_results = self._search_with_language(
                                parent_fallback,
                                media_type_hint,
                                search_year,
                                primary_language,
                            ) or self._search_with_language(
                                parent_fallback,
                                media_type_hint,
                                search_year,
                                secondary_language,
                            )
                            if parent_results:
                                parent_prepared = self._prepare_search_term(
                                    parent_fallback
                                )
                                (
                                    parent_exact_found,
                                    parent_exact,
                                ) = has_exact_match(
                                    parent_results,
                                    parent_prepared,
                                    search_year,
                                )
                                if parent_exact_found:
                                    parent_match_name = parent_exact.get(
                                        "name", parent_exact.get("title")
                                    )
                                    logger.info(
                                        f"父目录名搜索找到完全匹配: {parent_match_name}"
                                    )
                                    primary_results = [parent_exact]
                                    search_term = parent_fallback
                                    prepared_search_term = parent_prepared
                                else:
                                    primary_results = parent_results[:5]
                                    search_term = parent_fallback
                                    prepared_search_term = parent_prepared
                                    logger.info(
                                        f"父目录名搜索返回 {len(primary_results)} 个结果，"
                                        "使用前5个"
                                    )

            # ⚙ tv 证据门槛（在精确匹配缩减之前执行）：无剧集证据时立即剔除
            # tv 候选。否则同名剧集会在 has_exact_match 阶段独占精确匹配，把
            # 结果收窄成唯一的 tv 候选（如 Downloads/假面-2015-国语7.0.mp4
            # → 2015 韩剧《假面》），后续即使排除 tv 也已无候选可选。电影目录
            # 本身即电影语义，同样无条件剔除 tv 候选
            if self._tv_candidate_inadmissible(metadata):
                _pre_tv = len(primary_results)
                primary_results = [
                    r for r in primary_results if r.get("media_type") != "tv"
                ]
                if len(primary_results) != _pre_tv:
                    logger.info(
                        f"tv 证据不足（电影目录={bool(re.search(r'(?:^|[/\\])(?:电影|Movies)(?:[/\\]|$)', str(metadata.get('original_filename', '')).replace('\\', '/')))}）：搜索阶段剔除 "
                        f"{_pre_tv - len(primary_results)} 个 tv 候选"
                    )

            # 检查是否有完全匹配
            if primary_results:
                # 目标年份（供后续 _exact_match_key/_secondary_exact_match_key
                # 引用）：提前初始化，避免精确匹配为空时 NameError
                _track_target_year = ""
                # ⚙ 精确匹配词优先级：续集号合并后优先用完整标题（蜘蛛侠3）
                # 判定——用基础词（蜘蛛侠）判定会把第一部《蜘蛛侠》(2002) 也
                # 当成精确匹配，按人气误选；合并词无精确命中（如 "入青云01"
                # 实为剧集）再退到优化搜索词/原始搜索词
                _exact_terms = []
                if _sequel_merged_term and _sequel_merged_term != prepared_search_term:
                    _exact_terms.append(_sequel_merged_term)
                for _t in (prepared_search_term, search_term):
                    if _t and _t not in _exact_terms:
                        _exact_terms.append(_t)
                exact_match_found, exact_matches = False, []
                for _t in _exact_terms:
                    exact_match_found, exact_matches = has_exact_match(
                        primary_results, _t, search_year, return_all=True
                    )
                    if exact_match_found:
                        break

                if exact_matches:
                    # 目标年份：父目录年份优先（如 "猫和老鼠 (1940)"），否则文件名年份。
                    # Tom.and.Jerry.S01E30...1947 的 1947 可能是单集短片年份，
                    # 父目录 1940 才是剧集首播年；精确匹配多部同名剧时按年份优先
                    _track_target_year = ""
                    for _pt in reversed(
                        str(metadata.get("original_filename", ""))
                        .replace("\\", "/")
                        .split("/")[:-1]
                    ):
                        _my = re.search(r"\((\d{4})\)", _pt)
                        if _my:
                            _track_target_year = _my.group(1)
                            break
                    if not _track_target_year:
                        _track_target_year = str(metadata.get("year") or "")[:4]
                    logger.info(f"[DEBUG] 精确匹配共 {len(exact_matches)} 个:")
                    for _m in exact_matches:
                        logger.info(
                            f"  [DEBUG]   id={_m.get('id')}, name={_m.get('name')}, genre_ids={_m.get('genre_ids')}, popularity={_m.get('popularity')}, media_type={_m.get('media_type')}"
                        )

                    # 集数容量硬约束（先于年份/热度打分）：同名「电视剧 vs 动漫」
                    # 双条目时，集数容不下文件集号的条目一定不是本文件——如
                    # 《凡人修仙传》真人剧 30 集 vs 动画 206 集，S01E194 若先按
                    # 目录年份 2025 加分会把文件选进 30 集的真人剧条目
                    exact_matches = self._filter_candidates_by_episode_capacity(
                        exact_matches, metadata, "精确匹配"
                    )

                    # 获取字幕组类型映射
                    release_group = original_release_group or metadata.get(
                        "release_group", ""
                    )
                    logger.info(
                        f"[DEBUG] release_group='{release_group}', original_release_group='{original_release_group}', metadata.release_group='{metadata.get('release_group', '')}'"
                    )
                    preferred_type = None
                    if release_group:
                        # 仅使用精确匹配
                        if release_group in self._release_group_mapping:
                            preferred_type = self._release_group_mapping[release_group]
                            logger.info(
                                f"[DEBUG] release_group '{release_group}' 精确匹配 -> preferred_type={preferred_type}"
                            )
                        else:
                            logger.info(
                                f"[DEBUG] release_group '{release_group}' 未匹配任何映射"
                            )
                    else:
                        logger.info(f"[DEBUG] release_group 为空，无字幕组提示")

                    # 定义内容类型到动画特征的映射
                    def has_anime_genre(result):
                        genre_ids = result.get("genre_ids", [])
                        return 16 in genre_ids

                    # 如果有字幕组类型提示，优先选择匹配的结果
                    best_match = None

                    # 对电视剧精确匹配，预计算季年份加分
                    if media_type_hint == "tv" and year_int:
                        for _r in exact_matches:
                            if _r.get("_season_year_boost") is None:
                                _r["_season_year_boost"] = self._get_season_year_boost(
                                    _r["id"], year_int, _boost_season_arg
                                )

                    # 年份消歧 + 别名/译名识别：精确匹配（仅按 name/original_name）
                    # 年份全部不符且对应季也不在目标年份播出，但同批搜索结果中存在
                    # 年份吻合、且官方别名/译名命中搜索词的候选时，改用该候选。
                    # 例：Kakushigoto.S01E01.2026 → 2020 动画 name 正好是 Kakushigoto
                    # 被当唯一精确匹配；2026 剧版在 en-US 下叫 True Love in Disguise，
                    # 但其 JP 官方别名就是 Kakushigoto，单看 name/original_name 会漏。
                    if _track_target_year and exact_matches:
                        def _result_year_key(r):
                            return str(
                                r.get("first_air_date") or r.get("release_date") or ""
                            )[:4]

                        _year_ok_exact = [
                            r
                            for r in exact_matches
                            if _result_year_key(r) == _track_target_year
                            or (r.get("_season_year_boost") or 0) > 0
                        ]
                        if not _year_ok_exact:
                            _exact_ids = {r.get("id") for r in exact_matches}
                            _term_keys = {
                                self._normalize_title_for_alias(t)
                                for t in (
                                    _exact_terms
                                    or [prepared_search_term, search_term]
                                )
                                if t
                            }
                            _alias_year_candidates = []
                            for _cand in primary_results or []:
                                if _cand.get("id") in _exact_ids:
                                    continue
                                _cand_type = _cand.get("media_type") or media_type_hint
                                if media_type_hint and _cand_type != media_type_hint:
                                    continue
                                if _result_year_key(_cand) != _track_target_year:
                                    continue
                                # 集数容量硬约束：被容量过滤排除过的候选（如 194 集文件
                                # 对应的 30 集真人剧）不得被年份别名路径重新捞回
                                try:
                                    if (
                                        self._entry_can_hold_episode(
                                            int(_cand.get("id")), metadata
                                        )
                                        is False
                                    ):
                                        continue
                                except (TypeError, ValueError):
                                    pass
                                if self._candidate_has_alias(
                                    _cand, _cand_type or "tv", _term_keys
                                ):
                                    _alias_year_candidates.append(_cand)
                            if _alias_year_candidates:
                                _alias_year_candidates = (
                                    self._filter_candidates_by_episode_capacity(
                                        _alias_year_candidates,
                                        metadata,
                                        "年份别名精确匹配",
                                    )
                                )
                            if _alias_year_candidates:
                                _chosen = max(
                                    _alias_year_candidates,
                                    key=lambda r: r.get("popularity", 0),
                                )
                                logger.info(
                                    "年份别名精确匹配覆盖：目标年份 %s，"
                                    "原精确匹配 %s（%s）年份不符，改选 id=%s %s（%s）"
                                    % (
                                        _track_target_year,
                                        [
                                            (r.get("id"), _result_year_key(r))
                                            for r in exact_matches
                                        ],
                                        [
                                            r.get("name") or r.get("title")
                                            for r in exact_matches
                                        ],
                                        _chosen.get("id"),
                                        _chosen.get("name") or _chosen.get("title"),
                                        _result_year_key(_chosen),
                                    )
                                )
                                exact_matches = [_chosen]

                    def _exact_match_key(r):
                        _m_boost = 0
                        if _track_target_year:
                            _m_year = str(
                                r.get("first_air_date") or r.get("release_date") or ""
                            )[:4]
                            if _m_year == _track_target_year:
                                _m_boost = 10000
                        # 类型优先：解析器已有强 media_type 信号时，同类型结果压倒
                        # popularity 差异，避免 multi 搜索混入的异类（如日本剧场版
                        # movie 名与 tv 剧名同形）压过对应类型的正确条目。
                        # 例：'死神 千年血战篇 祸进谭' multi 搜索返回
                        # tv(id=333069, popularity=1.0) + movie(id=1669841,
                        # popularity=6.5, 剧场版)，tv 信号明确时只按 popularity
                        # 会选错 movie → 误走 LLM 兜底
                        _type_boost = 0
                        if media_type_hint and r.get("media_type") == media_type_hint:
                            _type_boost = 1_000_000
                        return (
                            r.get("popularity", 0)
                            + r.get("_season_year_boost", 0)
                            + _m_boost
                            + _type_boost
                        )

                    # 多完全匹配（歧义）+ 英文搜索词 + 父目录中文名可用时，
                    # 用父目录中文名取交集消除歧义：
                    #   "Beyond.The.Clouds" 9 个完全匹配撞韩剧《阳光满溢》，
                    #   但父目录 "云雀叫天录" 是国产剧主名，中文搜索取交集
                    #   → 命中唯一国产剧条目；唯一匹配/无中文父目录时不触发
                    if (
                        len(exact_matches) > 1
                        and not search_term_is_chinese
                        and metadata.get("parent_show_name")
                    ):
                        _pn = metadata["parent_show_name"]
                        if (
                            re.search(r"[\u4e00-\u9fff]", _pn)
                            and not self._is_garbage_show_candidate(_pn)
                            and _pn.upper() not in _LIBRARY_ROOT_WORDS
                        ):
                            try:
                                _parent_results = self._search_with_language(
                                    _pn, media_type_hint, None, "zh-CN"
                                )
                                if _parent_results:
                                    _parent_ids = {
                                        r.get("id")
                                        for r in _parent_results
                                        if r.get("id")
                                    }
                                    _intersect = [
                                        m
                                        for m in exact_matches
                                        if m.get("id") in _parent_ids
                                    ]
                                    if 1 <= len(_intersect) < len(exact_matches):
                                        logger.info(
                                            f"多完全匹配用父目录中文名 '{_pn}' "
                                            f"取交集: {len(exact_matches)} -> "
                                            f"{len(_intersect)}"
                                        )
                                        exact_matches = _intersect
                                    elif (
                                        len(_intersect) == 0
                                        and len(_parent_results) == 1
                                    ):
                                        # 无交集但父目录中文搜索唯一命中：
                                        # 命名者用中文目录指定主剧名，英文文件名
                                        # 是英译/通用名（撞同名剧），用父目录
                                        # 唯一结果消除歧义。
                                        # ⚙ 父目录条目还要过集数容量校验：
                                        # 目录可能是旧识别残留/无关文件夹名，
                                        # 如 Signal.S02E08.2026 放在
                                        # 豆豆与夸克之神秘朋友 (2026) 目录下，
                                        # 该条目 TMDB 只有 1 集，装不下
                                        # S02E08，不能覆盖文件名本身的
                                        # 精确匹配（Signal→信号 64840）。
                                        _pn_cand = _parent_results[0]
                                        _pn_can_hold = None
                                        if (
                                            (_pn_cand.get("media_type") or "tv")
                                            == "tv"
                                            and media_type_hint == "tv"
                                            and _pn_cand.get("id")
                                        ):
                                            try:
                                                _pn_can_hold = (
                                                    self._entry_can_hold_episode(
                                                        _pn_cand["id"], metadata
                                                    )
                                                )
                                            except Exception:
                                                _pn_can_hold = None
                                        if _pn_can_hold is False:
                                            logger.info(
                                                f"英文完全匹配与父目录中文名 '{_pn}' "
                                                f"无交集，父目录唯一命中 "
                                                f"id={_pn_cand.get('id')} "
                                                f"但集数容量装不下文件 "
                                                f"S{metadata.get('season')}E{metadata.get('episode')}"
                                                f"，保留文件名精确匹配"
                                            )
                                        else:
                                            logger.info(
                                                f"英文完全匹配与父目录中文名 '{_pn}' "
                                                f"无交集，但父目录唯一命中 "
                                                f"id={_pn_cand.get('id')}，采用之"
                                            )
                                            exact_matches = [_pn_cand]
                            except Exception as e:
                                logger.debug(f"父目录中文名交集筛选失败: {e}")

                    if len(exact_matches) == 1:
                        best_match = exact_matches[0]
                        logger.info(f"[DEBUG] 唯一精确匹配: id={best_match.get('id')}")
                    elif preferred_type == "anime":
                        anime_matches = [r for r in exact_matches if has_anime_genre(r)]
                        logger.info(
                            f"[DEBUG] 动漫过滤后 anime_matches={len(anime_matches)}个: {[{'id':_m.get('id'),'genre_ids':_m.get('genre_ids')} for _m in anime_matches]}"
                        )
                        if anime_matches:
                            best_match = max(anime_matches, key=_exact_match_key)
                            logger.info(
                                f"字幕组 '{release_group}' 映射为动漫，优先选择动画类型结果: id={best_match.get('id')}, name={best_match.get('name')}"
                            )
                        else:
                            best_match = max(exact_matches, key=_exact_match_key)
                            logger.warning(
                                f"[DEBUG] 无动画匹配结果，按 popularity+季年份 选择: id={best_match.get('id')}, name={best_match.get('name')}, genre_ids={best_match.get('genre_ids')}"
                            )
                    elif preferred_type == "drama":
                        drama_matches = [
                            r for r in exact_matches if not has_anime_genre(r)
                        ]
                        if drama_matches:
                            best_match = max(drama_matches, key=_exact_match_key)
                            logger.info(
                                f"字幕组 '{release_group}' 映射为电视剧，优先选择非动画类型结果"
                            )
                        else:
                            best_match = max(exact_matches, key=_exact_match_key)
                    else:
                        best_match = max(exact_matches, key=_exact_match_key)

                    logger.info(
                        f"找到完全匹配: {best_match.get('name', best_match.get('title'))}"
                        + (
                            f" (共{len(exact_matches)}个完全匹配，已根据字幕组类型/季年份选择)"
                            if len(exact_matches) > 1
                            else ""
                        )
                    )
                    results = [best_match]
                else:
                    # 保存第一次搜索结果
                    for result in primary_results:
                        if result.get("id") not in unique_ids:
                            all_results.append(result)
                            unique_ids.add(result.get("id"))

                    # 2. 仅在必要时进行第二次跨语言搜索
                    # 只有当第一次搜索结果少于3个或者没有明确匹配时，才进行跨语言搜索
                    secondary_results = []  # 初始化，避免变量未定义错误
                    if len(all_results) < 3:
                        logger.info(
                            f"第一次搜索结果较少({len(all_results)}个)，进行跨语言搜索"
                        )
                        # 跨语言搜索：不指定语言参数，让 TMDB 返回所有语言的结果
                        secondary_results = self._cross_language_search(
                            search_term,
                            media_type_hint,
                            search_year,
                            prepared_search_term,
                        )

                    # ⚙ 跨语言搜索同样剔除无剧集证据的 tv 候选：否则 tv 会在此
                    # 阶段经 has_exact_match 精确匹配被重新选中（如通用目录的
                    # "假面-2015-国语7.0.mp4"，跨语言搜索把 2015 韩剧再次精确
                    # 命中并收窄成唯一候选）
                    if self._tv_candidate_inadmissible(metadata):
                        _pre_s = len(secondary_results)
                        secondary_results = [
                            r for r in secondary_results if r.get("media_type") != "tv"
                        ]
                        if len(secondary_results) != _pre_s:
                            logger.info(
                                f"tv 证据不足：跨语言搜索剔除 "
                                f"{_pre_s - len(secondary_results)} 个 tv 候选"
                            )

                    # 检查跨语言搜索结果
                    if secondary_results:
                        exact_match_found, exact_matches = has_exact_match(
                            secondary_results,
                            prepared_search_term,
                            search_year,
                            return_all=True,
                        )
                        if exact_matches:
                            # 集数容量硬约束（同主搜索路径）：剔除已知容不下文件集号的候选
                            exact_matches = self._filter_candidates_by_episode_capacity(
                                exact_matches, metadata, "跨语言精确匹配"
                            )
                            # 获取字幕组类型映射
                            release_group = original_release_group or metadata.get(
                                "release_group", ""
                            )
                            preferred_type = None
                            if release_group:
                                # 仅使用精确匹配
                                if release_group in self._release_group_mapping:
                                    preferred_type = self._release_group_mapping[
                                        release_group
                                    ]

                            def has_anime_genre(result):
                                genre_ids = result.get("genre_ids", [])
                                return 16 in genre_ids

                            # 对电视剧精确匹配，预计算季年份加分
                            if media_type_hint == "tv" and year_int:
                                for _r in exact_matches:
                                    if _r.get("_season_year_boost") is None:
                                        _r["_season_year_boost"] = (
                                            self._get_season_year_boost(
                                                _r["id"],
                                                year_int,
                                                _boost_season_arg,
                                            )
                                        )

                            def _secondary_exact_match_key(r):
                                _m_boost = 0
                                if _track_target_year:
                                    _m_year = str(
                                        r.get("first_air_date")
                                        or r.get("release_date")
                                        or ""
                                    )[:4]
                                    if _m_year == _track_target_year:
                                        _m_boost = 10000
                                return (
                                    r.get("popularity", 0)
                                    + r.get("_season_year_boost", 0)
                                    + _m_boost
                                )

                            best_match = None
                            if len(exact_matches) == 1:
                                best_match = exact_matches[0]
                            elif preferred_type == "anime":
                                anime_matches = [
                                    r for r in exact_matches if has_anime_genre(r)
                                ]
                                if anime_matches:
                                    best_match = max(
                                        anime_matches, key=_secondary_exact_match_key
                                    )
                                    logger.info(
                                        f"字幕组 '{release_group}' 映射为动漫，优先选择动画类型结果"
                                    )
                                else:
                                    best_match = max(
                                        exact_matches, key=_secondary_exact_match_key
                                    )
                            elif preferred_type == "drama":
                                drama_matches = [
                                    r for r in exact_matches if not has_anime_genre(r)
                                ]
                                if drama_matches:
                                    best_match = max(
                                        drama_matches, key=_secondary_exact_match_key
                                    )
                                    logger.info(
                                        f"字幕组 '{release_group}' 映射为电视剧，优先选择非动画类型结果"
                                    )
                                else:
                                    best_match = max(
                                        exact_matches, key=_secondary_exact_match_key
                                    )
                            else:
                                best_match = max(
                                    exact_matches, key=_secondary_exact_match_key
                                )

                            logger.info(
                                f"在跨语言搜索中找到完全匹配: {best_match.get('name', best_match.get('title'))}"
                            )
                            results = [best_match]
                        else:
                            # 合并跨语言搜索结果
                            for result in secondary_results:
                                if result.get("id") not in unique_ids:
                                    all_results.append(result)
                                    unique_ids.add(result.get("id"))
                            results = all_results
                    else:
                        results = all_results
            else:
                # ⚙ 第一次搜索 0 条结果：跨语言搜索（language=None）是这里唯一
                # 还能多打的一枪——TMDB 索引按语言分片，条目可能只以原名/日文
                # 收录（如 GROTESQQQUE），指定 zh-CN/en-US 时就是匹配不到。
                # 旧逻辑直接走本 else 分支、只打一句「第一次搜索结果充足(0个)，
                # 跳过跨语言搜索」就放弃识别：0 条显然不是「充足」，措辞与语义
                # 都是反的，等于把 0 命中场景的一次补搜机会白白丢掉。
                results = []
                logger.info("第一次搜索无结果(0 个)，补做跨语言搜索")
                cross_results = self._cross_language_search(
                    search_term,
                    media_type_hint,
                    search_year,
                    prepared_search_term,
                )
                if cross_results:
                    logger.info(f"跨语言搜索返回 {len(cross_results)} 个结果")
                    # ⚙ 只采纳「完全匹配」（含年份守卫）：跨语言搜索对脏搜索词
                    # 常返回一堆子串噪音，若直接当候选，下游会因 results 非空而
                    # 不再跑备选策略（cleaned_name / 截断 / 分段剥离 / 父目录 /
                    # LLM），白白丢掉那些更能命中精确条目的手段。
                    _cross_ok, _cross_exact = has_exact_match(
                        cross_results, prepared_search_term, search_year
                    )
                    if _cross_ok:
                        results = [_cross_exact]
                        logger.info(
                            f"跨语言搜索找到完全匹配: "
                            f"{_cross_exact.get('name', _cross_exact.get('title'))}"
                        )
                        # 保存到缓存
                        self._search_cache[cache_key] = results
                    else:
                        logger.info(
                            "跨语言搜索无完全匹配，不采纳噪音，交由备选策略继续"
                        )
                else:
                    logger.info("跨语言搜索同样无结果，交由网页兜底/备选策略")

            # 确保results是列表类型
            if not isinstance(results, list):
                results = []

            if not results:
                logger.warning(f"没有找到匹配 '{search_term}' 的结果")

                # 检查 cleaned_name 是否是无效的季集格式，如果是直接跳过备选策略
                cleaned_name = metadata.get("cleaned_name", "")
                is_invalid_cleaned_name = False
                if cleaned_name:
                    cleaned_upper = cleaned_name.upper()
                    if re.match(r"^S\d+E\d+$", cleaned_upper):  # S01E01
                        is_invalid_cleaned_name = True
                    elif re.match(r"^第\d+[集话話]$", cleaned_name):  # 第11集
                        is_invalid_cleaned_name = True
                    elif re.match(r"^[EX]P?\d+$", cleaned_upper):  # E01, EP01
                        is_invalid_cleaned_name = True
                    elif re.match(r"^\d+$", cleaned_name):  # 纯数字
                        is_invalid_cleaned_name = True

                # 备选策略1：尝试使用 cleaned_name 搜索
                if (
                    not is_invalid_cleaned_name
                    and cleaned_name
                    and cleaned_name != search_term
                ):
                    logger.info(
                        f"尝试使用 cleaned_name '{cleaned_name}' 作为备选搜索词"
                    )
                    alt_results = self._search_with_language(
                        cleaned_name, media_type_hint, search_year, primary_language
                    ) or self._search_with_language(
                        cleaned_name, media_type_hint, search_year, secondary_language
                    )

                    if alt_results:
                        # 检查备选搜索是否有完全匹配
                        alt_prepared = self._prepare_search_term(cleaned_name)
                        alt_prepared_is_chinese = bool(
                            re.search(r"[\u4e00-\u9fff]", alt_prepared)
                        )
                        alt_primary = "zh-CN" if alt_prepared_is_chinese else "en-US"

                        alt_exact_found, alt_exact = has_exact_match(
                            alt_results, alt_prepared, search_year
                        )
                        if alt_exact_found:
                            logger.info(
                                f"备选搜索找到完全匹配: {alt_exact.get('name', alt_exact.get('title'))}"
                            )
                            results = [alt_exact]
                        elif alt_results:
                            results = alt_results[:5]  # 取前5个结果
                            logger.info(f"备选搜索返回 {len(results)} 个结果")

                # 备选策略1.4：剥离剧名尾部文本季号（"好搭档第二季" -> "好搭档"）
                # 中文数字季号（第二季/第十季）故意未在 _prepare_search_term 里
                # 统一剥离（避免改变现有搜索词语义）；仅当前面的搜索全部 0 结果时
                # 先剥离再试一次，命中后还会再走父目录/LLM 等后续兜底
                if not results:
                    _base_no_cn_season = re.sub(
                        r"\s*第[一二三四五六七八九十百千零〇两\d]+季$",
                        "",
                        search_term,
                    ).strip()
                    if (
                        _base_no_cn_season
                        and _base_no_cn_season != search_term
                        and len(_base_no_cn_season) >= 2
                    ):
                        logger.info(
                            f"剥离剧名尾部季后缀搜: '"
                            f"{search_term}' -> '{_base_no_cn_season}'"
                        )
                        alt_results = self._search_with_language(
                            _base_no_cn_season,
                            media_type_hint,
                            search_year,
                            primary_language,
                        ) or self._search_with_language(
                            _base_no_cn_season,
                            media_type_hint,
                            search_year,
                            secondary_language,
                        )
                        if alt_results:
                            _base_prepared = self._prepare_search_term(
                                _base_no_cn_season
                            )
                            _base_ok, _base_exact = has_exact_match(
                                alt_results, _base_prepared, search_year
                            )
                            if _base_ok:
                                logger.info(
                                    f"剥离季后缀找到完全匹配: "
                                    f"{_base_exact.get('name', _base_exact.get('title'))}"
                                )
                                results = [_base_exact]
                                search_term = _base_no_cn_season
                                prepared_search_term = _base_prepared
                            else:
                                results = alt_results[:5]
                                logger.info(
                                    f"剥离季后缀搜索返回 {len(results)} 个结果"
                                )

                # 备选策略1.5：剥离尾部续集数字变体（"Spy Kids 1" -> "Spy Kids"）
                # 续集号是否在 TMDB 收录名里不确定：Spider-Man 2 收录名含 2、
                # Spy Kids 1 收录名不含 1（就叫 Spy Kids）。主搜索带续集号
                # 0 结果（TMDB 按标题分词搜不到 "Spy Kids 1"）时，用无续集号
                # 标题 + 年份重搜。纯数字标题（1917）、无前缀（8 Mile）、
                # 中文数字标题（9条命/28天）均不匹配此形态，误伤风险低
                if not results:
                    _seq = re.match(r"^(.+?)[\s\-_.]+(\d{1,2})$", search_term)
                    if _seq and not re.match(r"^\d+$", _seq.group(1)):
                        alt_base = _seq.group(1)
                        logger.info(
                            f"剥离尾部续集数字变体搜索: "
                            f"'{search_term}' -> '{alt_base}'"
                        )
                        alt_results = self._search_with_language(
                            alt_base, media_type_hint, search_year, primary_language
                        ) or self._search_with_language(
                            alt_base, media_type_hint, search_year, secondary_language
                        )
                        if alt_results:
                            alt_exact_found, alt_exact = has_exact_match(
                                alt_results, alt_base, search_year
                            )
                            if alt_exact_found:
                                logger.info(
                                    f"续集数字变体找到完全匹配: "
                                    f"{alt_exact.get('name', alt_exact.get('title'))}"
                                )
                                results = [alt_exact]
                            else:
                                results = alt_results[:5]  # 取前5个结果
                                logger.info(
                                    f"续集数字变体搜索返回 {len(results)} 个结果"
                                )

                # 备选策略1.6：剥离括号内容变体
                # "在这世界(更多一些)的角落" -> "在这世界的角落"（TMDB 收录名
                # 通常不含括号副标题，如《在这世界的角落》加长版片名带
                # "(更多一些)" 但 TMDB 只有主条目 id=378108）。0 结果时才
                # 尝试，不影响正常命中；media_type 未定时 movie/tv 都试
                if not results:
                    _paren = re.sub(r"[（(][^（）()]*[）)]", "", search_term).strip()
                    if (
                        _paren
                        and _paren != search_term
                        and re.search(r"[\u4e00-\u9fff]", _paren)
                    ):
                        logger.info(
                            f"剥离括号内容变体搜索: " f"'{search_term}' -> '{_paren}'"
                        )
                        alt_results = self._search_with_language(
                            _paren,
                            media_type_hint or "movie",
                            search_year,
                            primary_language,
                        )
                        if not alt_results:
                            alt_results = self._search_with_language(
                                _paren,
                                media_type_hint or "tv",
                                search_year,
                                secondary_language,
                            )
                        if alt_results:
                            alt_exact_found, alt_exact = has_exact_match(
                                alt_results, _paren, search_year
                            )
                            if alt_exact_found:
                                logger.info(
                                    f"括号变体找到完全匹配: "
                                    f"{alt_exact.get('name', alt_exact.get('title'))}"
                                )
                                results = [alt_exact]
                                # 同步搜索词，否则后续年份守卫/exact 计算仍用
                                # 带括号的原词，无法识别完全匹配
                                search_term = _paren
                                prepared_search_term = _paren
                            else:
                                results = alt_results[:5]  # 取前5个结果
                                logger.info(f"括号变体搜索返回 {len(results)} 个结果")

                # 备选策略1.7：分段短篇/剧场版分段的 「Part N」剥离后重搜
                # 剧场版拆段发行的 PT 命名：
                #   Grotesqqque.YOROSHIKU.Girl.Part.2.2026.NF.WEB-DL.x264.AAC.mkv
                # “YOROSHIKU Girl”是分段名，TMDB 只有总条目
                # （GROTESQQQUE 2026，id=1313587），整串搜索必然 0 条。
                # 这里按「去掉 Part N → 逐词丢弃尾部词」生成候选，**只接受完全
                # 匹配（含年份守卫）**；末尾保留的分段号已写入 metadata["part"]，
                # 由命名阶段拼成输出文件名后缀（GROTESQQQUE Part 2 1080p...mkv）。
                # 只在搜索词带 Part/Pt 标记时触发，普通 0 结果标题不受影响。
                # ⚙ 只服务 movie/未知类型：日番 TV 的 "Part N" 是分割期（cour）
                # 标记而非分段名——进击的巨人 Final Season Part 1/2/3、呪術廻戦
                # 渋谷事変 等，TMDB 常把同一 IP 按 Part 拆成多个独立 TV 条目，
                # 剥掉 Part N 去搜「基底条目」会链到兄弟条目（Season 对照全错）。
                # 且解析器本身已把 cour 标记从 show_name 剥净（带 Part.2 的
                # TV 文件名 show_name 均干净），本策略对 TV 无益；带 season/
                # episode 证据（无论 hint 为何）同样不参与，防未知类型文件名
                # 里保留的 Part N 被误剥。
                if (
                    not results
                    and _PART_MARKER_RE.search(search_term)
                    and media_type_hint != "tv"
                    and not metadata.get("season")
                    and not metadata.get("episode")
                ):
                    for _seg_cand in _segment_part_search_candidates(search_term):
                        logger.info(
                            f"分段/Part 剥离变体搜索: '{search_term}' -> '{_seg_cand}'"
                        )
                        _seg_results = self._search_with_language(
                            _seg_cand, media_type_hint, search_year, primary_language
                        ) or self._search_with_language(
                            _seg_cand, media_type_hint, search_year, secondary_language
                        )
                        if not _seg_results:
                            continue
                        _seg_ok, _seg_exact = has_exact_match(
                            _seg_results, _seg_cand, search_year
                        )
                        if not _seg_ok:
                            logger.info(
                                f"分段/Part 剥离变体 '{_seg_cand}' 无完全匹配，"
                                f"继续缩短"
                            )
                            continue
                        logger.info(
                            f"分段/Part 剥离变体找到完全匹配: "
                            f"{_seg_exact.get('name', _seg_exact.get('title'))}"
                        )
                        results = [_seg_exact]
                        # 同步搜索词：否则后续年份守卫/精确匹配仍拿带分段名
                        # 的原词，无法识别出完全匹配（同括号变体的处理）
                        search_term = _seg_cand
                        prepared_search_term = _seg_cand
                        break

                # 备选策略2：智能截断剧名，尝试去除副标题后重新搜索
                # 适用于 "请吃红小豆吧！新年快乐" 格式，实际剧名是 "请吃红小豆吧"
                if not results and re.search(r"[\u4e00-\u9fff]", search_term):
                    # 尝试截断策略：按常见分隔符拆分
                    truncate_patterns = [
                        r"^(.+?)[！!？?\s]+.+$",  # 感叹号/问号分隔
                        r"^(.+?)～.+$",  # 波浪号分隔
                        r"^(.+?)\s+第\d+[集话話]",  # 集号前截断
                    ]
                    for truncate_pattern in truncate_patterns:
                        truncated_match = re.match(truncate_pattern, search_term)
                        if truncated_match:
                            truncated_name = truncated_match.group(1).strip()
                            if (
                                len(truncated_name) >= 2
                                and truncated_name != search_term
                                # ⚙ 截断结果不允许是纯季节词（"第一季"）/季标记
                                # （"S01"/"Season 1"）：这类搜索词 TMDB 会返回
                                # 大量任意剧集按人气误配（AGENTS.md「不做数字季号
                                # 截断」的配套防线）。
                                and not re.fullmatch(
                                    r"第[一二三四五六七八九十百千\d]+季|SEASON\s*\d+|S\d{1,2}|S\d{1,2}E\d+",
                                    truncated_name.strip(),
                                    re.IGNORECASE,
                                )
                            ):
                                logger.info(
                                    f"尝试截断搜索词: '{search_term}' -> '{truncated_name}'"
                                )
                                truncated_results = self._search_with_language(
                                    truncated_name,
                                    media_type_hint,
                                    search_year,
                                    primary_language,
                                ) or self._search_with_language(
                                    truncated_name,
                                    media_type_hint,
                                    search_year,
                                    secondary_language,
                                )
                                if truncated_results:
                                    logger.info(
                                        f"截断搜索找到 {len(truncated_results)} 个结果"
                                    )
                                    results = truncated_results[:5]
                                    break

                    # 如果上述截断策略都失败，尝试智能缩短策略
                    # 适用于中文名没有分隔符的情况（如 "请吃红小豆吧新年快乐"）
                    # 策略：尝试按2-4个字符逐步缩短
                    if not results and len(search_term) > 4:
                        # 常见的副标题关键词
                        subtitle_keywords = [
                            "新年快乐",
                            "特别篇",
                            "番外",
                            "剧场版",
                            "OVA",
                            "SP",
                        ]
                        for keyword in subtitle_keywords:
                            if search_term.endswith(keyword):
                                truncated_name = search_term[: -len(keyword)]
                                if len(truncated_name) >= 2:
                                    logger.info(
                                        f"尝试移除副标题关键词: '{search_term}' -> '{truncated_name}'"
                                    )
                                    truncated_results = self._search_with_language(
                                        truncated_name,
                                        media_type_hint,
                                        search_year,
                                        primary_language,
                                    ) or self._search_with_language(
                                        truncated_name,
                                        media_type_hint,
                                        search_year,
                                        secondary_language,
                                    )
                                    if truncated_results:
                                        logger.info(
                                            f"移除副标题后找到 {len(truncated_results)} 个结果"
                                        )
                                        results = truncated_results[:5]
                                        break

                # 备选策略2.5：用父目录名重新搜索 TMDB
                # 适用于文件名剧名与 TMDB 收录名不一致的情况（如英文文件名+中文目录名）
                parent_show_name = metadata.get("parent_show_name", "")
                if (
                    not results
                    and parent_show_name
                    and parent_show_name != search_term
                    and parent_show_name != cleaned_name
                ):
                    logger.info(
                        f"主搜索失败，尝试用父目录名搜索 TMDB: '{parent_show_name}'"
                    )
                    _p_lang = (
                        "zh-CN"
                        if re.search(r"[一-鿿]", parent_show_name)
                        else primary_language
                    )
                    _s_lang = "en-US" if _p_lang == "zh-CN" else "zh-CN"
                    parent_results = self._search_with_language(
                        parent_show_name, media_type_hint, search_year, _p_lang
                    ) or self._search_with_language(
                        parent_show_name,
                        media_type_hint,
                        search_year,
                        _s_lang,
                    )
                    if parent_results:
                        logger.info(f"父目录名搜索找到 {len(parent_results)} 个结果")
                        parent_prepared = self._prepare_search_term(parent_show_name)
                        parent_exact_found, parent_exact = has_exact_match(
                            parent_results, parent_prepared, search_year
                        )
                        if parent_exact_found:
                            logger.info(
                                f"父目录名搜索找到完全匹配: "
                                f"{parent_exact.get('name', parent_exact.get('title'))}"
                            )
                            results = [parent_exact]
                        elif parent_results:
                            results = parent_results[:5]
                            logger.info(f"父目录名搜索返回 {len(results)} 个结果")

            if not results:
                # 备选策略2.6：中文名搜索全空 → 回退文件名英文标题搜索
                # HMAX 批量搬运的站方译名常与 TMDB 中文名不一致
                # （[落魄家庭] → TMDB「雨中浪子」/Rain Dogs），中文名必然 miss；
                # 从原始文件名剥离中文方括号与技术段后取英文标题再搜一次，
                # 只接受完全匹配（含年份守卫），防同名误配
                eng_title = self._extract_english_title_from_path(
                    metadata.get("original_filename", "")
                )
                # 仅当原搜索词含中文（站方译名与 TMDB 中文名不一致）时才回退；
                # 纯英文标题不触发，避免把 "Blade Runner 2049" 截成 "Blade Runner" 误配
                if (
                    eng_title
                    and re.search(r"[\u4e00-\u9fff]", search_term or "")
                    and not re.search(r"[\u4e00-\u9fff]", eng_title)
                ):
                    logger.info(
                        f"中文名搜索无结果，尝试文件名英文标题回退搜索: '{eng_title}'"
                    )
                    for _eng_type in (
                        [media_type_hint] if media_type_hint else ["tv", "movie"]
                    ):
                        eng_results = self._search_with_language(
                            eng_title, _eng_type, search_year, "en-US"
                        )
                        if not eng_results:
                            continue
                        eng_ok, eng_exact = has_exact_match(
                            eng_results, eng_title, search_year
                        )
                        if eng_ok:
                            logger.info(
                                f"英文标题回退找到完全匹配: "
                                f"{eng_exact.get('name', eng_exact.get('title'))}"
                            )
                            results = [eng_exact]
                            search_term = eng_title
                            prepared_search_term = eng_title
                            break
                        logger.info(
                            f"英文标题回退 '{eng_title}' 在 {_eng_type} 下无完全匹配，跳过"
                        )

                # 备选策略3：LLM parse_filename 识别原始文件名
                # 如果启用了LLM兜底，用LLM解析原始文件名获取show_name
                if self._llm_fallback_enabled and self.llm_translator:
                    original_filename = metadata.get("original_filename", "")
                    logger.info(
                        f"备选策略1和2都失败，尝试LLM parse_filename识别: {original_filename}"
                    )
                    logger.debug(
                        f"DEBUG: LLM兜底时 original_filename = '{original_filename}'"
                    )

                    try:
                        # 传完整路径给 LLM（带缓存 + 并发合并）
                        # 缓存键排除文件名，使同一目录的多集共享一次 LLM 解析
                        llm_cache_key = self._build_llm_parse_cache_key(
                            original_filename, metadata.get("show_name", "")
                        )
                        llm_result = self._parse_filename_with_cache(
                            original_filename, llm_cache_key
                        )

                        if llm_result and llm_result.get("show_name"):
                            llm_show_name = llm_result["show_name"]
                            logger.info(
                                f"LLM parse_filename识别结果: show_name='{llm_show_name}'"
                            )

                            # 根据 LLM 返回结果判断媒体类型
                            llm_media_type = None
                            # 优先使用 LLM 返回的 media_type
                            if llm_result.get("media_type"):
                                llm_media_type = llm_result.get("media_type")
                                logger.info(f"LLM 返回 media_type: {llm_media_type}")
                            # 如果 LLM 返回了 episode 或 season，判断为电视剧
                            elif llm_result.get("episode") or llm_result.get("season"):
                                llm_media_type = "tv"
                                logger.debug(f"LLM 返回 episode/season，判断为电视剧")

                            # 集数/季数不由 LLM 覆盖：走到本分支说明「剧名」识别失败，
                            # 而集数/季数已由 GuessIt/正则从文件名解析（如 "剧名（2026）/01.mp4" → episode=1）。
                            # 更关键的是：后续集会命中缓存而不再进入本分支，
                            # 若在此处由 LLM 补上 season，会造成同目录文件季数不一致、路径被拆散
                            if llm_result.get("year"):
                                metadata["year"] = llm_result["year"]

                            # 确定用于搜索的媒体类型
                            search_media_type = llm_media_type or media_type_hint
                            logger.debug(
                                f"TMDB搜索媒体类型: {search_media_type} (llm={llm_media_type}, hint={media_type_hint})"
                            )

                            # 优先使用 LLM 返回的年份，否则使用之前提取的年份
                            llm_search_year = llm_result.get("year") or search_year
                            if llm_result.get("year"):
                                logger.debug(
                                    f"使用 LLM 返回的年份: {llm_result.get('year')}"
                                )

                            # 根据 LLM 返回的 show_name 重新判断搜索语言
                            llm_show_name_is_chinese = bool(
                                re.search(r"[\u4e00-\u9fff]", llm_show_name)
                            )
                            llm_primary_language = (
                                "zh-CN" if llm_show_name_is_chinese else "en-US"
                            )
                            llm_secondary_language = (
                                "en-US" if llm_show_name_is_chinese else "zh-CN"
                            )
                            logger.debug(
                                f"LLM show_name '{llm_show_name}' 包含中文: {llm_show_name_is_chinese}, 搜索语言: {llm_primary_language}"
                            )

                            # 用 LLM 返回的 show_name 搜索 TMDB
                            llm_search_results = self._search_with_language(
                                llm_show_name,
                                search_media_type,
                                llm_search_year,
                                llm_primary_language,
                            ) or self._search_with_language(
                                llm_show_name,
                                search_media_type,
                                llm_search_year,
                                llm_secondary_language,
                            )

                            if llm_search_results:
                                logger.info(
                                    f"LLM识别后搜索返回 {len(llm_search_results)} 个结果"
                                )
                                results = llm_search_results[:5]
                                # 重要：用 LLM 返回的 show_name 作为后续得分计算的搜索词
                                search_term = llm_show_name
                                search_year = llm_search_year
                            else:
                                # 如果 LLM 提供了 tmdb_corrected_title，用纠正后的标题重试
                                corrected_title = llm_result.get("tmdb_corrected_title")
                                if corrected_title:
                                    logger.info(
                                        f"LLM搜索无结果，尝试纠正后的TMDB标题: '{corrected_title}'"
                                    )
                                    corrected_results = self._search_with_language(
                                        corrected_title,
                                        search_media_type,
                                        llm_search_year,
                                        llm_primary_language,
                                    ) or self._search_with_language(
                                        corrected_title,
                                        search_media_type,
                                        llm_search_year,
                                        llm_secondary_language,
                                    )
                                    if corrected_results:
                                        logger.info(
                                            f"纠正标题后搜索返回 {len(corrected_results)} 个结果"
                                        )
                                        results = corrected_results[:5]
                                        search_term = corrected_title
                                        search_year = llm_search_year
                                    else:
                                        logger.warning(
                                            f"纠正标题后搜索仍无结果，识别失败"
                                        )
                                else:
                                    logger.warning(f"LLM识别后TMDB搜索无结果，识别失败")
                        else:
                            logger.warning(f"LLM parse_filename返回空结果，识别失败")
                    except Exception as e:
                        logger.error(f"LLM parse_filename失败: {e}")

            # 如果仍然没有结果，直接返回，不使用降级的show_name
            if not results:
                logger.warning(f"所有搜索策略失败，无法识别 '{search_term}'")
                # 目录 {tt} IMDB 已锁定类型但搜索失败（如 "少年汉尼拔 - Unrated"
                # 的搜索词污染 / 冒号变体搜不到）：用 find 的 tmdb_id + 目录名回填，
                # 保证已整理目录（带 {tt}）的文件绝不因搜索失败而丢失 ID
                _imdb_tid = metadata.pop("_imdb_fallback_tmdb_id", None)
                if _imdb_tid and not metadata.get("tmdb_id"):
                    metadata["tmdb_id"] = str(_imdb_tid)
                    _clean_parent = metadata.get("parent_show_name")
                    if _clean_parent:
                        metadata["show_name"] = _clean_parent
                    logger.info(
                        f"搜索失败，回填目录 IMDB tmdb_id={_imdb_tid} "
                        f"(show_name='{metadata.get('show_name')}')"
                    )
                metadata.setdefault("quality_tags", original_quality_tags)
                metadata.setdefault("year", "")
                metadata.setdefault("tmdb_id", "")
                # 电影目录信号兜底：/电影(or Movies)/ 目录 + 识别失败 → 类型定 movie
                # （用户把文件放进电影目录即电影语义；失败时不误配条目，但保留目录类型）
                _fp = str(metadata.get("original_filename", "")).replace("\\", "/")
                if re.search(
                    r"(?:^|/)(?:电影|Movies)(?:/|$)", _fp
                ) and not metadata.get("media_type"):
                    metadata["media_type"] = "movie"
                    metadata["_type_from_dir"] = True
                    logger.info(f"[电影目录] 识别失败，按目录信号兜底 media_type=movie")
                metadata.pop("parent_show_name", None)
                return metadata

            # 拼音/译名剧名（如 "Nuan Chun" = 暖春 / "The.City.of.Fog" = 雾都）：
            # 主搜索结果与搜索词无精确匹配时（常返回无关结果），父目录名搜索往往能
            # 精确命中 TMDB 收录名，用它替换 results 继续走类型过滤与 best_match 选择
            parent_name = metadata.get("parent_show_name", "")
            if results and parent_name and parent_name != search_term:
                # 目标年份：父目录年份优先（"猫和老鼠 (1940)" → 1940）
                _tgt_year = ""
                for _pt in reversed(
                    str(metadata.get("original_filename", ""))
                    .replace("\\", "/")
                    .split("/")[:-1]
                ):
                    _my = re.search(r"\((\d{4})\)", _pt)
                    if _my:
                        _tgt_year = _my.group(1)
                        break
                if not _tgt_year:
                    _tgt_year = str(metadata.get("year") or "")[:4]
                _cur_exact, _cur_matches = has_exact_match(
                    results, prepared_search_term, search_year, return_all=True
                )
                # 精确匹配年份与目录年份都不符（多部同名剧，如 2023 版 vs
                # 目录 "猫和老鼠 (1940)" 原版）→ 也尝试父目录名
                _year_mismatch = bool(
                    _cur_exact
                    and _tgt_year
                    and all(
                        str(r.get("first_air_date") or r.get("release_date") or "")[:4]
                        != _tgt_year
                        # ⚙ 本季播出年份命中目标年（_season_year_boost > 0，
                        # 如 Signal S02 2026 属于 2016 开播的《信号》）
                        # 不算年份不符，不能被父目录同名/无关目录劫走
                        and not (r.get("_season_year_boost") or 0)
                        for r in _cur_matches
                    )
                )
                if (not _cur_exact) or _year_mismatch:
                    # 搜索语言按父目录名语言选择：中文目录名用 zh-CN 优先，
                    # 否则 en-US 搜索返回英文名条目，精确匹配中文名必然失败
                    _p_lang = (
                        "zh-CN"
                        if re.search(r"[一-鿿]", parent_name)
                        else primary_language
                    )
                    _s_lang = "en-US" if _p_lang == "zh-CN" else "zh-CN"
                    parent_results = self._search_with_language(
                        parent_name, media_type_hint, search_year, _p_lang
                    ) or self._search_with_language(
                        parent_name, media_type_hint, search_year, _s_lang
                    )
                    if parent_results:
                        _p_exact, _p_matches = has_exact_match(
                            parent_results,
                            self._prepare_search_term(parent_name),
                            search_year,
                            return_all=True,
                        )
                        if _p_exact:
                            # ⚙ 父目录名命中的条目也要过集数容量硬约束：
                            # 目录可能是旧识别残留（如 Signal.S02E08 放在
                            # 只有 1 集的《豆豆与夸克》目录下），装不下
                            # 当前集号时不得覆盖文件名的精确匹配
                            _p_keep = []
                            for _pm in _p_matches:
                                _pm_ok = True
                                if (
                                    (_pm.get("media_type") or media_type_hint)
                                    == "tv"
                                    and media_type_hint == "tv"
                                    and _pm.get("id")
                                ):
                                    try:
                                        _pm_can = self._entry_can_hold_episode(
                                            _pm["id"], metadata
                                        )
                                    except Exception:
                                        _pm_can = None
                                    if _pm_can is False:
                                        _pm_ok = False
                                if _pm_ok:
                                    _p_keep.append(_pm)
                            if _p_keep:
                                _p_matches = _p_keep
                                results = _p_matches
                                search_term = parent_name
                                metadata["show_name"] = parent_name
                                logger.info(
                                    f"主搜索无精确匹配，父目录名 '{parent_name}' 精确命中，"
                                    f"改用: {_p_matches[0].get('name') or _p_matches[0].get('title')}"
                                )
                            else:
                                logger.info(
                                    f"父目录名 '{parent_name}' 命中条目集数容量"
                                    f"装不下 S{metadata.get('season')}E{metadata.get('episode')}"
                                    f"，不覆盖当前识别结果"
                                )

            # 电影目录上下文 + 只有季号无集号（如 "怪谈新耳袋：第二季 (2003)"）：
            # 电影系列常以"第N季"作副标题（TMDB 把"怪谈新耳袋：第一季"收录为 movie），
            # 此时 tv 精确命中也不可信——追加 movie 搜索结果并切换 hint，
            # 让类型过滤能选到 movie 条目（电影目录本身即强 movie 上下文）
            _movie_dir_ctx = bool(
                media_type_hint == "tv"
                and metadata.get("season") is not None
                and metadata.get("episode") is None
                and re.search(
                    r"(?:^|[/\\])(?:电影|Movies)(?:[/\\]|$)",
                    str(metadata.get("original_filename", "")).replace("\\", "/"),
                )
            )
            if _movie_dir_ctx:
                _mv_lang = (
                    "zh-CN" if re.search(r"[一-鿿]", search_term) else primary_language
                )
                _mv_alt = "en-US" if _mv_lang == "zh-CN" else "zh-CN"
                _mv_res = self._search_with_language(
                    search_term, "movie", search_year, _mv_lang
                ) or self._search_with_language(
                    search_term, "movie", search_year, _mv_alt
                )
                _mv_list = [
                    _r for _r in (_mv_res or []) if _r.get("media_type") == "movie"
                ]
                _file_year = str(metadata.get("year") or "")[:4]
                _mv_year = [
                    _r
                    for _r in _mv_list
                    if _file_year
                    and str(_r.get("release_date") or "")[:4] == _file_year
                ]
                _mv_pick = _mv_year or _mv_list
                if _mv_pick:
                    _have = {_r.get("id") for _r in results}
                    _add = [_r for _r in _mv_pick if _r.get("id") not in _have]
                    # 只要存在 movie 结果即切换 hint（即使全部已在 results 中，
                    # 通用搜索的混合结果里 movie 也会因类型过滤被选走）
                    results = results + _add
                    media_type_hint = "movie"
                    metadata["_media_type_confidence"] = max(
                        metadata.get("_media_type_confidence", 0.0), 0.6
                    )
                    logger.info(
                        f"[电影目录] 季号无集号（如电影系列副标题），切换 hint=movie，"
                        f"movie 候选 {len(_mv_pick)} 条（新增 {len(_add)}）: "
                        f"{[(_r.get('id'), _r.get('name') or _r.get('title')) for _r in _mv_pick[:6]]}"
                    )

            # 寻找最匹配的结果
            best_match = None

            # 使用标题相似度和流行度排序选择最佳结果
            # 根据置信度决定类型过滤的严格程度
            confidence = metadata.get("_media_type_confidence", 0.0)

            # 强 TV 信号保护标志：严格类型过滤无匹配且存在强 TV 信号时禁止降级混入其他类型
            type_degraded = False

            if media_type_hint and confidence >= 0.5:
                # 中高置信度：严格过滤类型
                type_matched_results = [
                    result
                    for result in results
                    if result.get("media_type") == media_type_hint
                ]
                if type_matched_results:
                    target_results = type_matched_results
                    logger.info(
                        f"严格类型过滤 (confidence={confidence:.2f}): "
                        f"{len(type_matched_results)}/{len(results)} 个结果匹配 {media_type_hint}"
                    )
                else:
                    # 没有匹配的类型结果，尝试用英文标题重试搜索
                    # 依次尝试: title(GuessIt) > en_title(regex)，清洗后用于TMDB搜索
                    # 强 TV 信号保护：高置信度 tv 判定且带 season+episode 时，
                    # 禁止降级混入 movie 结果反向覆盖类型
                    strong_tv_signal = (
                        media_type_hint == "tv"
                        and metadata.get("season") is not None
                        and metadata.get("episode") is not None
                    )
                    # 电影续集豁免：文件带年份且搜索结果中有同年份的 movie
                    # （如 "小精灵2 Gremlins 2 - The New Batch 1080p remux (1990)"
                    # → TMDB 电影 id=928 (1990)），中文续集名+英文双标题的
                    # season/episode 是续集号误判，允许降级到 movie
                    if strong_tv_signal and metadata.get("year"):
                        _file_year = str(metadata["year"])
                        for _r in results:
                            _ry = str(
                                _r.get("release_date") or _r.get("first_air_date") or ""
                            )[:4]
                            if _r.get("media_type") == "movie" and _ry == _file_year:
                                logger.warning(
                                    f"电影续集豁免：存在与文件名年份 {_file_year} 匹配的"
                                    f"movie 结果 (id={_r.get('id')})，season/episode 疑为"
                                    f"续集号，允许降级"
                                )
                                strong_tv_signal = False
                                break
                    en_title = metadata.get("title") or metadata.get("en_title", "")
                    if en_title:
                        # 清洗：去季集标记、年份，替换dots
                        cleaned = re.sub(
                            r"[.\s]*S\d+E\d+[.\s]*",
                            " ",
                            str(en_title),
                            flags=re.IGNORECASE,
                        )
                        cleaned = re.sub(r"[.\s]*\d{4}[.\s]*", " ", cleaned)
                        cleaned = cleaned.replace(".", " ").strip()
                        if not cleaned:
                            cleaned = en_title.replace(".", " ")
                    else:
                        cleaned = ""

                    if (
                        cleaned
                        and cleaned.strip().lower() != search_term.strip().lower()
                    ):
                        logger.info(
                            f"中文搜索无 {media_type_hint} 类型结果，"
                            f"尝试英文标题搜索: '{cleaned}'"
                        )
                        en_results = self._search_with_language(
                            cleaned, media_type_hint, search_year, "en-US"
                        ) or self._search_with_language(
                            cleaned, media_type_hint, search_year, None
                        )
                        if en_results:
                            en_type_matched = [
                                r
                                for r in en_results
                                if r.get("media_type") == media_type_hint
                            ]
                            if en_type_matched:
                                results = en_results
                                search_term = cleaned
                                target_results = en_type_matched
                                logger.info(
                                    f"英文标题搜索找到 {len(en_type_matched)} 个"
                                    f" {media_type_hint} 类型结果"
                                )
                            else:
                                logger.warning(
                                    f"英文标题搜索也无 {media_type_hint} 类型结果，"
                                    f"使用原结果"
                                )
                                if strong_tv_signal:
                                    logger.warning(
                                        f"存在强 TV 信号 (season={metadata.get('season')}, "
                                        f"episode={metadata.get('episode')})，"
                                        f"拒绝降级混入 movie 结果，保持 tv 判定"
                                    )
                                    type_degraded = True
                                else:
                                    target_results = results
                        else:
                            logger.warning(f"英文标题搜索无结果")
                            if strong_tv_signal:
                                logger.warning(
                                    f"存在强 TV 信号 (season={metadata.get('season')}, "
                                    f"episode={metadata.get('episode')})，"
                                    f"拒绝降级混入 movie 结果，保持 tv 判定"
                                )
                                type_degraded = True
                            else:
                                target_results = results
                    else:
                        logger.warning(
                            f"TMDB 搜索无 {media_type_hint} 类型结果 "
                            f"(confidence={confidence:.2f})，使用所有结果"
                        )
                        if strong_tv_signal:
                            logger.warning(
                                f"存在强 TV 信号 (season={metadata.get('season')}, "
                                f"episode={metadata.get('episode')})，"
                                f"拒绝降级混入 movie 结果，保持 tv 判定"
                            )
                            type_degraded = True
                        else:
                            target_results = results
            else:
                # 低置信度或无类型提示：不过滤
                target_results = results
                if media_type_hint:
                    logger.info(
                        f"低置信度 (confidence={confidence:.2f})，不过滤类型，"
                        f"使用所有 {len(results)} 个结果"
                    )

            # 强 TV 信号保护：严格类型过滤找不到匹配的 tv 结果时，
            # 禁止降级混入 movie 结果，保持已判定的 tv 类型
            # （但不直接返回：先尝试「父目录名搜索 + LLM 兜底」补救，
            #   否则英文文件名 + 中文目录名（如 The.City.of.Fog.S01E08… 在
            #   "雾都 (2012)" 目录下）会搜不到 TMDB 且跳过 LLM 兜底）
            if type_degraded:
                logger.warning(
                    f"强 TV 信号保护生效，TMDB 搜索无 tv 类型结果，"
                    f"保持 media_type=tv 判定 (season={metadata.get('season')}, "
                    f"episode={metadata.get('episode')})"
                )

                # 补救 1：父目录名搜索（中文目录名往往是 TMDB 收录名）
                parent_name = metadata.get("parent_show_name", "")
                if parent_name and parent_name != search_term:
                    logger.info(
                        f"主搜索无 tv 类型结果，尝试用父目录名搜索 TMDB: "
                        f"'{parent_name}'"
                    )
                    parent_results = self._search_with_language(
                        parent_name, media_type_hint, search_year, primary_language
                    ) or self._search_with_language(
                        parent_name, media_type_hint, search_year, secondary_language
                    )
                    if parent_results:
                        parent_prepared = self._prepare_search_term(parent_name)
                        parent_exact_found, parent_exact = has_exact_match(
                            parent_results, parent_prepared, search_year
                        )
                        results = (
                            [parent_exact] if parent_exact_found else parent_results[:5]
                        )
                        target_results = results
                        search_term = parent_name
                        type_degraded = False
                        logger.info(
                            f"父目录名 '{parent_name}' 搜索找到 {len(results)} 个结果，"
                            f"解除降级"
                        )

                # 补救 2：LLM 兜底识别（把完整路径交给 LLM，带缓存 + 并发合并）
                if type_degraded and self._llm_fallback_enabled and self.llm_translator:
                    original_filename = metadata.get("original_filename", "")
                    llm_cache_key = self._build_llm_parse_cache_key(
                        original_filename, metadata.get("show_name", "")
                    )
                    llm_result = self._parse_filename_with_cache(
                        original_filename, llm_cache_key
                    )
                    if llm_result and llm_result.get("show_name"):
                        llm_show_name = llm_result["show_name"]
                        llm_media_type = llm_result.get("media_type") or (
                            "tv"
                            if (llm_result.get("episode") or llm_result.get("season"))
                            else None
                        )
                        search_media_type = llm_media_type or media_type_hint
                        llm_search_year = llm_result.get("year") or search_year
                        if llm_result.get("year"):
                            metadata["year"] = llm_result["year"]
                        llm_name_is_chinese = bool(
                            re.search(r"[\u4e00-\u9fff]", llm_show_name)
                        )
                        llm_results = self._search_with_language(
                            llm_show_name,
                            search_media_type,
                            llm_search_year,
                            "zh-CN" if llm_name_is_chinese else "en-US",
                        ) or self._search_with_language(
                            llm_show_name,
                            search_media_type,
                            llm_search_year,
                            "en-US" if llm_name_is_chinese else "zh-CN",
                        )
                        if llm_results:
                            results = llm_results[:5]
                            target_results = results
                            search_term = llm_show_name
                            search_year = llm_search_year
                            type_degraded = False
                            logger.info(
                                f"LLM 兜底识别 '{llm_show_name}' 搜索到 "
                                f"{len(results)} 个结果，解除降级"
                            )

                if type_degraded:
                    metadata["quality_tags"] = original_quality_tags
                    metadata["release_group"] = original_release_group
                    metadata.pop("parent_show_name", None)
                    return metadata

            # 计算标题相似度并按相似度和流行度排序
            # 剔除 person/company 等非媒体条目（search_multi 无年份重搜会混入
            # 人物/公司，如 "映像" 的 "薄荷映像" person 条目 popularity 高
            # 会被误选成 best_match 导致识别失败/None）
            target_results = [
                r for r in target_results if r.get("media_type") in ("movie", "tv", "")
            ]
            # ⚙ tv 证据门槛：tv 候选仅在有剧集证据时可选。
            # 电影目录（或 movie hint）本身即电影语义——与 [电影目录] 识别
            # 失败兜底策略一致（用户把文件放进电影目录即电影语义）——无条件
            # 排除 tv 候选；通用目录下，无任何剧集证据（无 season/episode、
            # 无显式季/集标记、非裸集号、非剧集布局目录）的单文件也不得输出
            # tv（"假面-2015-国语7.0.mp4" 的"仅年份撞车"同名剧集是误配高发
            # 形态）：宁可识别失败留空类型，也不误配成电视剧。
            # ⚠️ 不把 metadata.media_type == "movie" 纳入排除条件：该值可能是
            # regex 层对无季集文件的默认标签（如 "斗破丨苍穹/210 4K.mkv" 的
            # L2 episode=210 在 regex 之后才解析），此时仍需允许 tv 候选参与
            # 匹配（严格类型过滤会按置信度处理）
            _movie_dir_ctx = bool(
                re.search(
                    r"(?:^|[/\\])(?:电影|Movies)(?:[/\\]|$)",
                    str(metadata.get("original_filename", "")).replace("\\", "/"),
                )
            )
            if self._tv_candidate_inadmissible(metadata):
                _pre_tv = len(target_results)
                target_results = [
                    r for r in target_results if r.get("media_type") != "tv"
                ]
                if len(target_results) != _pre_tv:
                    logger.info(
                        f"tv 证据不足（电影目录={_movie_dir_ctx}）：排除 "
                        f"{_pre_tv - len(target_results)} 个 tv 候选，仅保留 movie 候选"
                    )
            # 集数容量硬约束（同精确匹配路径）：无精确匹配时也先剔除已知
            # 容不下文件集号的 tv 候选，避免季年份加分把人气低的错误条目选走
            target_results = self._filter_candidates_by_episode_capacity(
                target_results, metadata, "候选排序"
            )
            search_term_lower = search_term.lower()

            # 对电视剧结果预计算季年份加分
            tv_season_year_boost: Dict[int, int] = {}
            if media_type_hint == "tv" and year_int:
                for _r in target_results:
                    if _r.get("media_type") == "tv":
                        boost = self._get_season_year_boost(
                            _r["id"], year_int, _boost_season_arg
                        )
                        if boost:
                            tv_season_year_boost[_r["id"]] = boost

            def calculate_score(result):
                title = result.get("name", result.get("title", "")).lower()
                original_name = result.get("original_name", "").lower()

                # 标准化搜索词和标题，移除所有非字母数字和中文的字符（包括中文点(·)）
                normalized_search = re.sub(
                    r"[^\w\s\u4e00-\u9fff]", "", search_term_lower
                )
                normalized_search = re.sub(r"\s+", "", normalized_search)

                normalized_title = re.sub(r"[^\w\s\u4e00-\u9fff]", "", title)
                normalized_title = re.sub(r"\s+", "", normalized_title)

                normalized_original = re.sub(r"[^\w\s\u4e00-\u9fff]", "", original_name)
                normalized_original = re.sub(r"\s+", "", normalized_original)

                # 繁简转换：确保繁体和简体可以正确匹配
                normalized_search = normalize_chinese(normalized_search)
                normalized_title = normalize_chinese(normalized_title)
                normalized_original = normalize_chinese(normalized_original)

                # 定义通用数字字符集（用于模糊匹配）
                # 包括：阿拉伯数字(0-9)、中文数字(一二三四五六七八九十)、罗马数字(Ⅰ-Ⅹ, ⅰ-ⅹ)
                digit_pattern = "[0-9一二三四五六七八九十ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩⅰⅱⅲⅳⅵⅶⅷⅸⅹⅺⅻⅼⅽⅾⅿ]+"
                # 进一步标准化：仅移除【尾部】数字序列（续集/季号模糊匹配，
                # 如 "蜘蛛侠3" -> "蜘蛛侠"）。
                # ⚠️ 不能全位置移除：中文数字在标题开头/中间时是标题本体的一部分——
                # "四喜临门" ≠ "喜临门"、"双喜临门" ≠ "喜临门"，全位置抠数字会让
                # 所有 "X喜临门" 类标题崩到 "喜临门" 上，fuzzy 得 15000 分，恰好
                # 绕过「年份守卫」的 _exact_ok 阈值，把电影目录里的文件误配成
                # 无关联的 tv（如 "四喜临门 (2008)" 被识别成 tv 喜临门 (2004)）
                trailing_digit_pattern = digit_pattern + r"$"
                fuzzy_search = re.sub(trailing_digit_pattern, "", normalized_search)
                fuzzy_title = re.sub(trailing_digit_pattern, "", normalized_title)
                fuzzy_original = re.sub(trailing_digit_pattern, "", normalized_original)

                score = 0
                # 1. 完全匹配得分最高（在标准化后的字符串上）
                if (
                    normalized_search == normalized_title
                    or normalized_search == normalized_original
                ):
                    score = 20000
                # 2. 模糊匹配：移除所有数字后，搜索词和标题完全匹配
                elif fuzzy_search == fuzzy_title or fuzzy_search == fuzzy_original:
                    score = 15000
                # 3. 搜索词是标题的显著子集（在标准化后的字符串上）
                elif (
                    normalized_search in normalized_title and len(normalized_search) > 1
                ):
                    # # 检查标题是否明显比搜索词长（超过30%）
                    # # 如果是，这可能是衍生作品（如"黑袍纠察队：恶魔"），应降低得分
                    # title_len = len(normalized_title)
                    # search_len = len(normalized_search)
                    # if title_len > search_len * 1.3:
                    #     # 标题明显更长，降低得分
                    #     score = 500
                    #     logger.debug(f"标题 '{normalized_title}' 明显长于搜索词 '{normalized_search}'，降低得分")
                    # else:
                    score = 1000
                # 4. 标题是搜索词的子集（在标准化后的字符串上）
                elif (
                    normalized_title in normalized_search and len(normalized_title) > 1
                ):
                    score = 500

                season_year_boost = (
                    tv_season_year_boost.get(result.get("id"), 0)
                    if result.get("media_type") == "tv"
                    else 0
                )
                total_score = score + result.get("popularity", 0) + season_year_boost
                return total_score

            # 按得分排序
            sorted_results = sorted(target_results, key=calculate_score, reverse=True)
            # 年份守卫（防模糊标题 popularity 误配）：
            # 文件带明确年份（如 "映像 (1975)"）且为 movie 上下文时，
            # 候选条目必须匹配该年份（±1 容差），否则拒绝 popularity 兜底——
            # "映像" 的 tv 候选是"别对映像研出手！"(2020)、movie 候选是
            # "封印映像N"系列，全是不相关结果，宁识别失败（走电影目录兜底）
            # 也不误配错误条目。
            # 仅当存在精确标题匹配（score>=15000）时例外（翻拍/收录年份偏差）。
            # ⚠️ 仅 movie 上下文守卫：tv 季年份天然分散（"死神 千年血战篇"
            # 目录年份 2026 但首播 2022），守卫会误杀剧集
            best_match = None
            _file_year = str(metadata.get("year") or "")[:4]
            _is_movie_ctx = (
                metadata.get("media_type") == "movie" or media_type_hint == "movie"
            )
            # 电影目录（/电影/ or /Movies/）本身即电影语义信号：不带显式类型
            # 提示的电影目录文件（如 "映像 (1975) - 2160p..."）也应启用年份守卫
            if not _is_movie_ctx:
                _fp_ctx = str(metadata.get("original_filename", "")).replace("\\", "/")
                _is_movie_ctx = bool(
                    re.search(r"(?:^|/)(?:电影|Movies)(?:/|$)", _fp_ctx)
                )
            if _file_year and _file_year.isdigit() and _is_movie_ctx:
                # ±3 容差：电影首映年 vs 文件名年份常见偏差（发行年/首映年），
                # 如 "在这世界（更多一些）的角落" 文件名 2019 对应 TMDB 2016 条目
                _years = {str(int(_file_year) + d) for d in range(-3, 4)}
                if not self._filename_has_episode_form(metadata):
                    # 零剧集形态 + 电影上下文：精确标题优先于年份撞车。
                    # "假面-2015-国语7.0.mp4" 的年份匹配候选全是子串弱匹配
                    # （"假面骑士"系列）时，宁选标题精确的《假面》(1966/2007)
                    # 也不误配无关系列电影（tv 候选已在上一步整体排除）
                    _exact_cands = [
                        r for r in sorted_results if calculate_score(r) >= 15000
                    ]
                    _both = [
                        r
                        for r in _exact_cands
                        if str(r.get("release_date") or r.get("first_air_date") or "")[
                            :4
                        ]
                        in _years
                    ]
                    _cands = _both or _exact_cands
                    if _cands:
                        best_match = _cands[0]
                    else:
                        _yr_matched = [
                            r
                            for r in sorted_results
                            if str(
                                r.get("release_date") or r.get("first_air_date") or ""
                            )[:4]
                            in _years
                        ]
                        if _yr_matched:
                            best_match = _yr_matched[0]
                else:
                    _yr_matched = [
                        r
                        for r in sorted_results
                        if str(r.get("release_date") or r.get("first_air_date") or "")[
                            :4
                        ]
                        in _years
                    ]
                    if _yr_matched:
                        best_match = _yr_matched[0]
                    else:
                        _exact_ok = [
                            r for r in sorted_results if calculate_score(r) >= 15000
                        ]
                        if _exact_ok:
                            best_match = _exact_ok[0]
                        else:
                            # 年份为空的候选不算"不匹配"（web fallback 结果常缺
                            # release_date，如 Spy Kids → 网页命中但日期无法解析）：
                            # 仅放行 movie 类型且年份未知的候选——tv 剧集年份未知
                            # 不可信（多季/特番常缺日期，"秘蔵映像！藤圭子熱唱"
                            # 这类子串命中的 tv 特番若放行必然错配成剧）；
                            # 仅当候选全都有明确年份且都偏差（或未知年份全是 tv）
                            # 时才拒绝
                            _unknown_movie = [
                                r
                                for r in sorted_results
                                if not str(
                                    r.get("release_date")
                                    or r.get("first_air_date")
                                    or ""
                                )[:4]
                                and r.get("media_type") == "movie"
                            ]
                            if _unknown_movie:
                                best_match = _unknown_movie[0]
                                logger.warning(
                                    f"年份守卫：文件年份 {_file_year}，无年份匹配候选，"
                                    f"但存在年份未知 movie 候选 "
                                    f"{_unknown_movie[0].get('title') or _unknown_movie[0].get('name')}，"
                                    f"允许（web 结果常缺日期）"
                                )
                            else:
                                logger.warning(
                                    f"年份守卫：文件年份 {_file_year}，候选无匹配年份条目"
                                    f"（{[ (r.get('name') or r.get('title'), str(r.get('release_date') or r.get('first_air_date'))[:4]) for r in sorted_results[:4]]}），"
                                    f"拒绝 popularity 兜底，识别失败"
                                )
            else:
                best_match = sorted_results[0] if sorted_results else None
            logger.info(
                f"找到最匹配的结果: {best_match.get('name', best_match.get('title')) if best_match else 'None'} (类型: {best_match.get('media_type') if best_match else '-'}, 得分: {calculate_score(best_match) if best_match else 0})"
            )
            # 保存 genre_ids 用于判断动画类型（搜索结果中有，详情API中文版可能丢失动画标签）
            metadata["genre_ids"] = (
                best_match.get("genre_ids", []) if best_match else []
            )

            # 3. 确保结果有效
            if not best_match:
                logger.warning(f"没有找到有效的匹配结果")
                # 电影目录信号兜底：/电影(or Movies)/ 目录 + 识别失败 → 类型定 movie
                # （用户把文件放进电影目录即电影语义；失败时不误配条目，但保留目录类型）
                _fp = str(metadata.get("original_filename", "")).replace("\\", "/")
                if re.search(
                    r"(?:^|/)(?:电影|Movies)(?:/|$)", _fp
                ) and not metadata.get("media_type"):
                    metadata["media_type"] = "movie"
                    metadata["_type_from_dir"] = True
                    logger.info(f"[电影目录] 识别失败，按目录信号兜底 media_type=movie")
                # 确保返回的metadata包含必要字段
                metadata.setdefault("quality_tags", original_quality_tags)
                metadata.setdefault("year", "")
                metadata.setdefault("tmdb_id", "")
                metadata.pop("parent_show_name", None)
                return metadata

            # 获取详细信息
            media_type = best_match.get("media_type", "tv")

            # 定义获取中文详细信息的辅助函数
            def is_chinese(text):
                """检测文本是否包含中文"""
                return bool(re.search(r"[\u4e00-\u9fff]", text))

            # 使用专门的API获取更详细的信息，优先使用中文
            if media_type == "tv":
                # 先尝试获取中文详细信息
                details = self.tmdb_client.get_tv_details(
                    best_match["id"], language="zh-CN"
                )
                # 如果中文信息不完整，尝试获取英文信息
                if not details or not (details.get("name") or details.get("overview")):
                    details = self.tmdb_client.get_tv_details(
                        best_match["id"], language="en-US"
                    )
                    if details:
                        logger.info("中文电视剧信息不完整，使用英文信息")
                if not details:
                    logger.warning(f"无法获取TV详情(ID: {best_match['id']})")
                    # 确保返回原始metadata，而不是False
                    metadata.pop("parent_show_name", None)
                    return metadata
                # 保存原始标题
                original_name = metadata.get("show_name")
                metadata["original_show_name"] = original_name
                # 丰富元数据，优先使用中文标题
                # 无论标题是否为中文，都设置完整的元数据
                if details.get("name") and is_chinese(details["name"]):
                    metadata["show_name"] = details["name"]
                    logger.info(f"使用中文标题: {details['name']}")
                else:
                    metadata["show_name"] = (
                        original_name  # 优先使用原始标题，不覆盖为英文
                    )

                # 无论标题是否为中文，都设置完整的元数据
                metadata["overview"] = details.get("overview", "")
                metadata["rating"] = details.get("vote_average", 0)
                metadata["vote_count"] = details.get("vote_count", 0)
                metadata["tagline"] = details.get("tagline", "")
                metadata["genres"] = [
                    genre["name"] for genre in details.get("genres", [])
                ]
                self._apply_tmdb_taxonomy_to_metadata(metadata, details)
                metadata["original_name"] = details.get("original_name", "")
                metadata["original_language"] = details.get("original_language", "")
                metadata["adult"] = details.get("adult", False)
                metadata["origin_country"] = details.get("origin_country", [])
                metadata["first_air_date"] = details.get("first_air_date", "")
                metadata["last_air_date"] = details.get("last_air_date", "")
                metadata["status"] = details.get("status", "")
                metadata["number_of_seasons"] = details.get("number_of_seasons", 0)
                metadata["number_of_episodes"] = details.get("number_of_episodes", 0)
                metadata["tmdb_id"] = best_match["id"]

                # 内容分级
                content_ratings = details.get("content_ratings", {}).get("results", [])
                for cr in content_ratings:
                    if cr.get("iso_3166_1") in ("US", "CN"):
                        metadata["certification"] = cr.get("rating", "")
                        break

                # 外部ID（IMDB, TVDB）
                try:
                    external_ids = self.tmdb_client.get_external_ids(
                        best_match["id"], "tv"
                    )
                    if external_ids:
                        if external_ids.get("imdb_id"):
                            metadata["imdb_id"] = external_ids["imdb_id"]
                        if external_ids.get("tvdb_id"):
                            metadata["tvdb_id"] = external_ids["tvdb_id"]
                        if external_ids.get("tvrage_id"):
                            metadata["tvrage_id"] = external_ids["tvrage_id"]
                except Exception as e:
                    logger.debug(f"获取电视剧外部ID失败: {e}")

                # 打印调试信息
                logger.info(
                    f"TMDB元数据: language={metadata.get('original_language')}, country={metadata.get('origin_country')}, genres={metadata.get('genres')}"
                )

                # 提取年份 - 确保年份被正确设置
                if details.get("first_air_date"):
                    metadata["year"] = details["first_air_date"].split("-")[0]
                    logger.debug(f"从TMDB获取到年份: {metadata['year']}")
                else:
                    # 如果没有first_air_date，尝试从搜索结果中获取
                    if "first_air_date" in best_match and best_match["first_air_date"]:
                        metadata["year"] = best_match["first_air_date"].split("-")[0]
                        logger.debug(f"从搜索结果获取到年份: {metadata['year']}")
                    else:
                        # 确保year字段存在，避免后续处理出错
                        if "year" not in metadata:
                            metadata["year"] = ""
                        logger.debug(
                            f"没有找到年份信息，使用现有year: {metadata['year']}"
                        )

                # 获取网络信息
                if "networks" in details:
                    metadata["networks"] = [
                        network["name"] for network in details["networks"]
                    ]

                # 保存图片路径
                metadata["poster_path"] = details.get("poster_path", "")
                metadata["backdrop_path"] = details.get("backdrop_path", "")

                # 获取季信息（包含季海报）
                if "seasons" in details:
                    metadata["seasons_info"] = [
                        {
                            "season_number": s.get("season_number"),
                            "name": s.get("name", ""),
                            "poster_path": s.get("poster_path", ""),
                            "air_date": s.get("air_date", ""),
                            "episode_count": s.get("episode_count", 0),
                        }
                        for s in details["seasons"]
                        if s.get("season_number", 0) > 0  # 排除特别篇
                    ]
                    logger.debug(f"获取到 {len(metadata['seasons_info'])} 个季信息")

                # 获取演职人员信息
                credits = self.tmdb_client.get_tv_credits(best_match["id"])
                if credits:
                    # 只取前10位演员
                    metadata["cast"] = [
                        {
                            "id": actor.get("id"),
                            "name": actor["name"],
                            "character": actor.get("character", ""),
                            "profile_path": actor.get("profile_path", ""),
                        }
                        for actor in credits.get("cast", [])[:10]
                    ]
                    # 只取导演和编剧
                    metadata["crew"] = [
                        {"id": crew.get("id"), "name": crew["name"], "job": crew.get("job", "")}
                        for crew in credits.get("crew", [])
                        if crew.get("job") in ["Director", "Writer", "Creator"]
                    ][
                        :5
                    ]  # 限制数量

                # 如果有剧集信息，尝试找到对应的剧集
                self._ensure_season(metadata, entry_year)

                if metadata.get("season") and metadata.get("episode"):
                    # 处理连集 (如 115-120)，提取第一个集号用于搜索
                    search_episode = (
                        str(metadata["episode"]).split("-")[0]
                        if "-" in str(metadata["episode"])
                        else metadata["episode"]
                    )

                    try:
                        # 获取剧集详细信息，优先使用中文
                        episode_details = self.tmdb_client.get_tv_episode_details(
                            best_match["id"],
                            metadata["season"],
                            search_episode,
                            language="zh-CN",
                        )

                        # 如果中文剧集信息不完整，尝试获取英文信息
                        if not episode_details or not episode_details.get("name"):
                            episode_details_en = (
                                self.tmdb_client.get_tv_episode_details(
                                    best_match["id"],
                                    metadata["season"],
                                    metadata["episode"],
                                    language="en-US",
                                )
                            )
                            if episode_details_en:
                                logger.info("中文剧集信息不完整，使用英文信息")
                                episode_details = episode_details_en

                        # 设置剧集信息（无论中英文）
                        if episode_details:
                            metadata["episode_name"] = episode_details.get("name", "")
                            metadata["episode_overview"] = episode_details.get(
                                "overview", ""
                            )
                            metadata["air_date"] = episode_details.get("air_date", "")
                            metadata["episode_rating"] = episode_details.get(
                                "vote_average", 0
                            )
                            # 保存剧集缩略图路径
                            metadata["still_path"] = episode_details.get(
                                "still_path", ""
                            )
                            logger.debug(
                                f"获取到剧集信息: name={metadata['episode_name']}, still_path={metadata['still_path']}"
                            )
                    except Exception as e:
                        logger.warning(f"获取剧集详情失败: {e}")
            else:
                # 获取电影详细信息，优先使用中文
                details = self.tmdb_client.get_movie_details(
                    best_match["id"], language="zh-CN"
                )
                # 如果中文信息不完整，尝试获取英文信息
                if not details or not (details.get("title") or details.get("overview")):
                    details = self.tmdb_client.get_movie_details(
                        best_match["id"], language="en-US"
                    )
                    if details:
                        logger.info("中文电影信息不完整，使用英文信息")
                if not details:
                    logger.warning(f"无法获取电影详情(ID: {best_match['id']})")
                    # 确保返回原始metadata，而不是False
                    metadata.pop("parent_show_name", None)
                    return metadata
                # 与 TV 分支一致：搜索命中后立即落 tmdb_id，
                # 不能只依赖 external_ids 接口（失败/无数据时 tmdb_id 会丢）
                metadata["tmdb_id"] = best_match["id"]
                # 保存原始标题，并处理None值情况
                original_title = metadata.get("title")
                original_show_name = metadata.get("show_name")
                # 丰富元数据，优先使用中文标题
                # 无论是否是中文标题，都设置所有元数据字段
                if details.get("title") and is_chinese(details["title"]):
                    metadata["title"] = details["title"]
                    # 同步更新 show_name，确保电影名称一致性
                    metadata["show_name"] = details["title"]
                    logger.info(f"使用中文标题: {details['title']}")
                else:
                    # 如果原始标题为None或空字符串，使用TMDB的原始标题
                    tmdb_title = original_title or details.get("original_title", "")
                    metadata["title"] = tmdb_title
                    # 同步更新 show_name
                    if tmdb_title:
                        metadata["show_name"] = tmdb_title
                    logger.info(f"使用原始标题: {metadata['title']}")

                # 始终设置其他元数据字段
                metadata["overview"] = details.get("overview", "")
                metadata["rating"] = details.get("vote_average", 0)
                metadata["vote_count"] = details.get("vote_count", 0)
                metadata["tagline"] = details.get("tagline", "")
                metadata["genres"] = [
                    genre["name"] for genre in details.get("genres", [])
                ]
                self._apply_tmdb_taxonomy_to_metadata(metadata, details)
                metadata["original_title"] = details.get("original_title", "")
                metadata["original_language"] = details.get("original_language", "")
                metadata["adult"] = details.get("adult", False)
                metadata["origin_country"] = details.get("origin_country", [])
                metadata["production_countries"] = [
                    c["iso_3166_1"] for c in details.get("production_countries", [])
                ]
                metadata["release_date"] = details.get("release_date", "")
                # 提取电影年份
                if metadata["release_date"]:
                    metadata["year"] = metadata["release_date"].split("-")[0]
                    logger.debug(f"从TMDB获取到电影年份: {metadata['year']}")
                metadata["runtime"] = details.get("runtime", 0)
                metadata["status"] = details.get("status", "")
                metadata["budget"] = details.get("budget", 0)
                metadata["revenue"] = details.get("revenue", 0)

                # 内容分级
                content_ratings = details.get("content_ratings", {}).get("results", [])
                for cr in content_ratings:
                    if cr.get("iso_3166_1") in ("US", "CN"):
                        metadata["certification"] = cr.get("rating", "")
                        break

                # 演职人员（从 append_to_response=credits 中提取）
                if "credits" in details and details["credits"].get("cast"):
                    cast_data = details["credits"]["cast"][:10]
                    metadata["cast"] = [
                        {
                            "id": actor.get("id"),
                            "name": actor["name"],
                            "character": actor.get("character", ""),
                            "profile_path": actor.get("profile_path", ""),
                        }
                        for actor in cast_data
                    ]
                if "credits" in details and details["credits"].get("crew"):
                    crew_data = details["credits"]["crew"]
                    metadata["crew"] = [
                        {"id": memb.get("id"), "name": memb["name"], "job": memb.get("job", "")}
                        for memb in crew_data
                        if memb.get("job") in ("Director", "Writer", "Creator")
                    ][:5]

                # 制作公司（用于 studio）
                if details.get("production_companies"):
                    metadata["production_companies"] = [
                        comp["name"] for comp in details["production_companies"]
                    ]

                # 获取外部ID信息
                external_ids = self.tmdb_client.get_external_ids(
                    best_match["id"], "movie"
                )
                if external_ids:
                    metadata["imdb_id"] = external_ids.get("imdb_id", "")
                    metadata["tmdb_id"] = external_ids.get("id", "")
                    logger.info(
                        f"获取到外部ID: IMDB={metadata['imdb_id']}, TMDB={metadata['tmdb_id']}"
                    )

                # 获取评论（如果可用）
                if "reviews" in details and details["reviews"].get("results"):
                    metadata["reviews"] = [
                        {"author": review["author"], "content": review["content"]}
                        for review in details["reviews"]["results"][:3]  # 只取前3条评论
                    ]

                # 保存图片路径
                metadata["poster_path"] = details.get("poster_path", "")
                metadata["backdrop_path"] = details.get("backdrop_path", "")

            # 设置媒体类型 - 以TMDB结果为准（调用方通过 _merge_metadata + locked_fields 保护已锁定字段）
            # 强 TV 信号保护：存在 season+episode 时拒绝被 movie 结果反向覆盖
            if media_type == "movie" and (
                metadata.get("season") is not None
                and metadata.get("episode") is not None
            ):
                logger.warning(
                    f"best_match 类型为 movie 但存在强 TV 信号 "
                    f"(season={metadata.get('season')}, "
                    f"episode={metadata.get('episode')})，保持 tv 判定"
                )
            else:
                metadata["media_type"] = media_type
            # 恢复原始的quality_tags和release_group
            metadata["quality_tags"] = original_quality_tags
            metadata["release_group"] = original_release_group
            # parent_show_name 仅作为 TMDB 搜索备选，不进入最终元数据
            metadata.pop("parent_show_name", None)

            # 保存到缓存（供同一剧集的其他集数使用）
            self._save_to_tmdb_cache(metadata, search_alias=entry_show_name)

            return metadata
        except Exception as e:
            logger.error(f"TMDB enrichment failed: {e}")
            # 确保quality_tags和release_group存在
            metadata["quality_tags"] = original_quality_tags
            metadata["release_group"] = original_release_group
            metadata.pop("parent_show_name", None)
            # 确保year和tmdb_id字段存在，避免后续处理出错
            if "year" not in metadata:
                metadata["year"] = ""
            if "tmdb_id" not in metadata:
                metadata["tmdb_id"] = ""
            # 尝试从搜索结果中保存 genre_ids（即使API调用失败也可能有搜索结果）
            if "genre_ids" not in metadata and best_match:
                metadata["genre_ids"] = best_match.get("genre_ids", [])
            return metadata

    def _determine_anime_subcategory(
        self, metadata: Dict, origin_countries: List, original_language: str
    ) -> str:
        """根据元数据确定动漫子分类（国漫、日番、欧美动漫等）"""
        return determine_anime_subcategory(
            metadata,
            origin_countries,
            original_language,
            adult=metadata.get("adult", False),
        )

    def _determine_category(self, metadata: Dict) -> str:
        """根据元数据确定视频的分类目录"""
        return determine_category(
            metadata,
            self._release_group_mapping,
            tmdb_id=metadata.get("tmdb_id"),
        )

    def generate_new_path(
        self,
        metadata: Dict,
        rule_type: Optional[str] = None,
        original_path: Optional[Union[str, Path]] = None,
        output_dir: Optional[Path] = None,
    ) -> Path:
        """
        根据元数据和指定的命名规则生成新的组织路径。

        Args:
            metadata (Dict): 包含视频元数据的字典
            rule_type (str, optional): 命名规则类型 (tv_show, movie, anime, simple)
            original_path (Path, optional): 原始文件路径，用于保留文件扩展名
            output_dir (Path, optional): 输出目录，用于检测文件冲突

        Returns:
            Path: 生成的新路径
        """
        # 转换original_path为Path对象，如果它是字符串的话
        if original_path and isinstance(original_path, str):
            original_path = Path(original_path)

        # 确定媒体类型和适当的命名规则
        media_type = metadata.get("media_type")
        if rule_type is None:
            if media_type == "movie":
                rule_type = "movie"
            elif media_type == "tv" or (
                metadata.get("season") and metadata.get("episode")
            ):
                rule_type = "tv_show"
            else:
                rule_type = "simple"

        # 获取对应的命名模板
        template = self.naming_rules.get(rule_type, self.naming_rules["simple"])

        # ⚙ 分段短篇（Part N）：把分段号作为后缀写进**文件名部分**
        # 默认模板（Movies/{show_name} ({year}).../{show_name} {quality_tags}）
        # 没有 {part} 占位符，不改模板也要能输出
        #   GROTESQQQUE (2026) {tmdbid=1313587}/GROTESQQQUE Part 2 1080p...mkv
        # 同一条目的多段共用目录、文件名靠 Part N 区分（否则同名冲突）。
        # 剧集模板不动（分段标记在剧集命名里没有位置语义）。
        if rule_type in ("movie", "simple"):
            template = _inject_part_suffix(
                template,
                str(metadata.get("part") or "").strip(),
                str(
                    metadata.get("title")
                    or metadata.get("original_title")
                    or metadata.get("show_name")
                    or ""
                ),
            )

        # 准备用于格式化的变量字典，优先使用原始标题
        def safe_int(val, default=1):
            # 注意：0 是合法集号（S01E00），不能按 falsy 回退到 default=1
            if val is None or val == "":
                return default
            if isinstance(val, int):
                return val
            if str(val).isdigit():
                return int(val)
            return val  # 保持为字符串 (如 115-120)

        # 检查是否是OVA/特别篇，如果是则设置为Season 0
        is_special = False
        if original_path and original_path.name:
            # 检查文件名是否包含特别篇标识（使用正则表达式精确匹配，避免部分匹配）
            special_patterns = [
                r"\bOVA\b",  # 匹配独立的OVA
                r"\bOVA0?1\b",
                r"\bOVA0?2\b",
                r"\bOVA0?3\b",
                r"\bOVA0?4\b",
                r"\bOVA0?5\b",
                r"\bOVA0?6\b",
                r"\bOVA0?7\b",
                r"\bOVA0?8\b",
                r"\bOVA0?9\b",
                r"\bOVA10\b",
                r"(?<!\w)SP(?!\w)",  # 匹配独立的SP，排除SPY等词
                r"(?<=\[)Special(?=\])",  # [Special] 格式
                r"\bSpecial\s*(?:Episode|EP|Ep)\b",  # Special Episode 格式
                r"\bSpecial\s*\d+\b",  # Special 01 格式
                r"\bSpecial\b(?=\s*\.\w+$)",  # Special.mkv 格式（在文件名末尾）
                r"特别篇",  # 中文关键词
                r"番外篇",  # 中文关键词
            ]
            filename_upper = original_path.name.upper()
            for pattern in special_patterns:
                if re.search(pattern, filename_upper, re.IGNORECASE):
                    is_special = True
                    break

        # 如果是特别篇且文件名无明确季号（SxxExx/第N季/Season N），
        # 设置季数为0（TMDB 特别篇常收录在 S00）；文件名有明确季号时尊重之
        # （如 "Eclipse.of.Illusion.SP.The.Miasma.War.S01E06" 的 S01 是
        # 特别篇独立剧集自己的季，不该被 SP 关键词强制改成 S00）
        file_has_explicit_season = bool(
            re.search(
                r"(?i)(?:^|[\s\-_.(（])s\d{1,2}(?:e\d+)?(?:$|[\s\-_.)）])|第\d+季|season\s*\d+",
                original_path.name,
            )
        )
        if is_special and not file_has_explicit_season:
            season = 0
        else:
            season = safe_int(metadata.get("season", 1))

        episode = safe_int(metadata.get("episode", 1))

        # 补零辅助
        s_str = f"{season:02d}" if isinstance(season, int) else str(season)
        e_str = f"{episode:02d}" if isinstance(episode, int) else str(episode)

        # 处理各种条件后缀
        year = metadata.get("year", "")
        tmdb_id = metadata.get("tmdb_id", "")

        # 确保年份被正确添加，即使year为空也不影响其他逻辑
        year_suffix = f" ({year})" if year and year != "" else ""
        year_bracket_suffix = f" [{year}]" if year and year != "" else ""
        year_dot_suffix = f".{year}" if year and year != "" else ""

        tmdbid_suffix = f" {{tmdbid={tmdb_id}}}" if tmdb_id else ""
        tmdbid_bracket_suffix = f" [{tmdb_id}]" if tmdb_id else ""
        tmdbid_dot_suffix = f".{tmdb_id}" if tmdb_id else ""
        tmdbid_raw = tmdb_id if tmdb_id else ""

        en_title_suffix = (
            f".{metadata.get('en_title')}" if metadata.get("en_title") else ""
        )
        web_source = (
            f".{metadata.get('web_source')}" if metadata.get("web_source") else ""
        )
        edition = f".{metadata.get('edition')}" if metadata.get("edition") else ""
        part = f".{metadata.get('part')}" if metadata.get("part") else ""
        # 与 {part}（带前导点，用于点号分隔模板）等价的空格版写法：
        #   movie_format = .../{show_name}{part_suffix} {quality_tags}
        # 模板引用 {part} 或 {part_suffix} 时，_inject_part_suffix 不再自动插入。
        part_suffix = f" {metadata.get('part')}" if metadata.get("part") else ""
        video_format = (
            f"{metadata.get('video_format')}" if metadata.get("video_format") else ""
        )
        video_codec = (
            f".{metadata.get('video_codec')}" if metadata.get("video_codec") else ""
        )
        audio_codec = (
            f".{metadata.get('audio_codec')}" if metadata.get("audio_codec") else ""
        )
        customization = (
            f".{metadata.get('customization')}" if metadata.get("customization") else ""
        )
        customization_suffix = (
            f"-{metadata.get('customization')}" if metadata.get("customization") else ""
        )
        release_group = (
            f"-{metadata.get('release_group')}" if metadata.get("release_group") else ""
        )
        release_group_suffix = (
            f"-{metadata.get('release_group')}" if metadata.get("release_group") else ""
        )

        # 电视剧季集格式
        season_episode = f"S{s_str}E{e_str}"

        format_vars = {
            "title": self._sanitize_filename(
                metadata.get("title")
                or metadata.get("original_title")
                or metadata.get("show_name", "Unknown Title")
            ),
            "year": metadata.get("year", ""),
            "year_suffix": year_suffix,
            "year_bracket_suffix": year_bracket_suffix,
            "year_dot_suffix": year_dot_suffix,
            "tmdbid_suffix": tmdbid_suffix,
            "tmdbid_bracket_suffix": tmdbid_bracket_suffix,
            "tmdbid_dot_suffix": tmdbid_dot_suffix,
            "tmdb_id": tmdb_id,  # 直接提供tmdb_id变量
            "tmdbid_raw": tmdbid_raw,  # 直接提供原始tmdb_id
            "en_title_suffix": en_title_suffix,
            "web_source": web_source,
            "edition": edition,
            "part": part,
            "part_suffix": part_suffix,
            "video_format": video_format,
            "video_codec": video_codec,
            "audio_codec": audio_codec,
            "customization": customization,
            "customization_suffix": customization_suffix,
            "release_group": release_group,
            "release_group_suffix": release_group_suffix,
            "season_episode": season_episode,
            "show_name": self._sanitize_filename(
                metadata.get(
                    "show_name", metadata.get("original_show_name", "Unknown Show")
                )
            ),
            "season": season,
            "episode": episode,
            "episode_name": self._sanitize_filename(metadata.get("episode_name", "")),
            "movie_name": self._sanitize_filename(
                metadata.get("title")
                or metadata.get("original_title")
                or metadata.get("show_name", "Unknown Movie")
            ),
            "anime_name": self._sanitize_filename(
                metadata.get(
                    "show_name", metadata.get("original_show_name", "Unknown Anime")
                )
            ),
            "season_name": f"Season {s_str}",
            "quality_tags": metadata.get("quality_tags", ""),
            "quality_tags_suffix": (
                f" {metadata.get('quality_tags', '')}"
                if metadata.get("quality_tags", "")
                else ""
            ),
        }

        try:
            # 提取后缀名：优先使用 original_path，其次使用 metadata 中的 extension 备份
            file_ext = ""
            if original_path and original_path.suffix:
                file_ext = original_path.suffix
            elif metadata.get("extension"):
                # 正则表达式阶段提取的后缀
                file_ext = metadata.get("extension")
                if file_ext and not file_ext.startswith("."):
                    file_ext = "." + file_ext

            # 检查模板是否使用了Jinja2语法
            if "{{" in template and "}}" in template:
                # 使用Jinja2模板引擎处理
                jinja_template = Template(template)

                # 准备Jinja2模板需要的变量
                jinja_vars = {
                    "title": (
                        format_vars["show_name"]
                        if format_vars.get("show_name")
                        else format_vars.get("movie_name", "Unknown Title")
                    ),
                    "year": year,
                    "tmdbid": tmdb_id,
                    "season": season,
                    "episode": episode,
                    "season_episode": format_vars["season_episode"],
                    "videoFormat": format_vars.get("video_format", ""),
                    "webSource": metadata.get("web_source", ""),
                    "edition": metadata.get("edition", ""),
                    "videoCodec": metadata.get("video_codec", ""),
                    "audioCodec": metadata.get("audio_codec", ""),
                    "customization": metadata.get("customization", ""),
                    "releaseGroup": metadata.get("release_group", ""),
                    "part": metadata.get("part", ""),
                    "part_suffix": format_vars["part_suffix"],
                    "fileExt": file_ext,  # 注入后缀变量
                    "quality_tags": format_vars["quality_tags"],
                    "quality_tags_suffix": format_vars["quality_tags_suffix"],
                    "show_name": format_vars["show_name"],
                    "movie_name": format_vars["movie_name"],
                    "episode_name": format_vars["episode_name"],
                }

                # 渲染Jinja2模板
                path_str = jinja_template.render(**jinja_vars)
            else:
                # 使用原始的Python format字符串处理
                # 预处理模板，处理自定义的 {tmdbid=tmdbid} 格式
                processed_template = template

                # 预处理年份格式，当year为空时移除年份部分
                if not year:
                    processed_template = processed_template.replace(" ({year})", "")
                    processed_template = processed_template.replace("({year})", "")

                # 使用临时占位符避免format()解析
                tmdbid_placeholder = "__TMDBID_PLACEHOLDER__"
                if tmdb_id:
                    # 将 {tmdbid=tmdbid} 替换为临时占位符
                    processed_template = processed_template.replace(
                        "{tmdbid=tmdbid}", tmdbid_placeholder
                    )
                else:
                    # 如果没有tmdb_id，移除这个占位符
                    processed_template = processed_template.replace(
                        " {tmdbid=tmdbid}", ""
                    )
                    processed_template = processed_template.replace(
                        "{tmdbid=tmdbid}", ""
                    )

                # 使用模板生成路径
                path_str = processed_template.format(**format_vars)

                # 替换临时占位符为实际的tmdbid字符串
                if tmdb_id:
                    tmdbid_str = f"{{tmdbid={tmdb_id}}}"
                    path_str = path_str.replace(tmdbid_placeholder, tmdbid_str)

            # 占位符为空时模板会留尾部空格（``{show_name} {season_episode} {quality_tags}``
            # 的 quality_tags 为空 → ``剧名 S01E01 .mp4``）：逐段去首尾空白
            path_str = _strip_path_segment_spaces(path_str)

            # 强化后缀保护：如果生成的路径还没有后缀，强制追加
            if file_ext and not path_str.lower().endswith(file_ext.lower()):
                path_str = path_str + file_ext

            path = Path(path_str)

            # 确定分类目录
            category_path = self._determine_category(metadata)

            # 获取基础分类
            base_category = "TV Shows" if media_type == "tv" else "Movies"

            # 组合分类目录和文件名，避免重复的基础分类
            if path.parts and path.parts[0] == base_category:
                # 如果path已经包含了base_category，就去掉path的第一个部分
                full_path = Path(category_path) / Path(*path.parts[1:])
            else:
                full_path = Path(category_path) / path

            # 检测并处理文件冲突
            if output_dir:
                full_output_path = output_dir / full_path
                full_path = self._handle_file_conflict(full_output_path)

            logger.info(f"generate_new_path output: {full_path}")
            return full_path
        except KeyError as e:
            logger.error(
                f"Naming template missing required variable: {e}. Using default path structure."
            )
            # 如果模板格式失败，使用默认结构
            if not metadata.get("show_name"):
                raise ValueError("Cannot generate path without show name")

            # Base structure: Show Name/Season X/Show Name - SXXEXX - Episode Name
            show_name = self._sanitize_filename(metadata["show_name"])
            season = metadata.get("season", "1")
            episode = metadata.get("episode", "1")
            episode_name = self._sanitize_filename(metadata.get("episode_name", ""))

            # Format season and episode numbers
            season_str = (
                f"Season {int(season):02d}"
                if str(season).isdigit()
                else f"Season {season}"
            )
            episode_str = (
                f"E{int(episode):02d}" if str(episode).isdigit() else f"E{episode}"
            )

            # Build filename
            filename_parts = [show_name, f"S{int(season):02d}{episode_str}"]
            if episode_name:
                filename_parts.append(episode_name)

            filename = " - ".join(filename_parts)

            # 如果提供了原始路径，保留扩展名
            if original_path and original_path.suffix:
                filename += original_path.suffix

            # 直接使用文件名，不添加分类目录前缀
            base_path = Path(f"{filename}")

            # 不添加分类目录前缀
            return base_path

        return path

    def _sanitize_filename(self, name: str) -> str:
        """Sanitize a string to be safe for use as a filename."""
        return sanitize_filename(name)

    def _handle_file_conflict(self, file_path: Path) -> Path:
        """处理文件冲突"""
        return handle_file_conflict(file_path)

    def set_naming_rules(self, rules: Dict[str, str]) -> None:
        """设置自定义命名规则"""
        for media_type, template in rules.items():
            if media_type in self.naming_rules:
                self.naming_rules[media_type] = template
                logger.info(f"Updated naming rule for {media_type}: {template}")
            else:
                logger.warning(f"Unknown media type for naming rule: {media_type}")
