import os
import sys
import json
import configparser
import logging
from typing import Dict, Any, List, Optional

# 配置日志记录器
logger = logging.getLogger(__name__)

# 默认配置值
DEFAULT_CONFIG = {
    "monitoring": {
        "watch_dir": "",
        "output_dir": "",
        "poll_interval": 10,
        "supported_extensions": [".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv"],
        "use_polling": False,
        "polling_interval": 5,
        "path_mappings": {},  # 用于将下载器返回的路径映射到主机实际路径，例如："/downloads": "F:/Downloads"
        # 目录监控相关配置
        "enable_directory_monitor": False,
        "directory_watch_dir": "",
        "directory_output_dir": "",
        "directory_organize_mode": "copy",
        "directory_scrape_metadata": True,
        "directory_metadata_format": "nfo",
        "directory_polling_interval": 5,
    },
    "emos": {
        "auth_token": "",
        "base_url": "https://emos.best",
        "file_storage": "default",
        "chunk_size_mb": 50,
        "max_workers": 3,
        "skip_existing_media": True,
    },
    "p123": {
        "token": "",
        "username": "",
        "password": "",
        "parent_id": 0,
        "max_workers": 4,
        "organize_source_id": 0,
        "organize_target_id": 0,
    },
    "recycle_clean": {
        # 是否启用网盘回收站定时清理
        "enabled": False,
        # 要清理的网盘，逗号分隔（当前已支持 p123）
        "providers": ["p123"],
        # 每天执行的时间点，HH:MM，可用逗号配置多个，例如 "04:00,16:00"
        "daily_at": "04:00",
        # 启动时若当天时间点已过且未执行过，补跑一次
        "catch_up_on_start": True,
        # 启动后立即执行一次（调试用）
        "run_on_start": False,
        # 清理结果推送 Telegram 通知
        "notify_telegram": True,
        # 统计回收站时最多遍历的条目数，防止超大回收站拖慢
        "max_items": 5000,
    },
    "cloud189": {
        "username": "",
        "password": "",
        "cookie": "",
        "parent_folder_id": "-11",
        "family_id": "",
        "max_workers": 5,
        "strm_server": "",  # STRM 服务器地址，如 http://192.0.2.0:5000
        "strm_output_dir": "",  # STRM 文件输出目录
        "delete_after": False,  # 上传完成后删除云端文件
        "empty_recycle_bin": False,  # 上传完成后清空回收站
        "generate_cas": False,  # 上传成功后生成 .cas 文件（用于秒传校验）
        "cas_output_dir": "",  # .cas 文件输出目录，留空则输出到程序同级目录下的 cas/ 文件夹
        "cas_upload_url": "",  # 外部 .cas 上传 API 地址
        "cas_upload_api_key": "",  # 外部 .cas 上传 API 的 Bearer 认证密钥
    },
    "yun139": {
        "authorization": "",  # Base64编码的认证信息
        "cloud_type": "personal_new",  # 云盘类型: personal_new, personal, family, group
        "cloud_id": "",  # 家庭云/群组云ID
        "parent_id": "/",  # 根目录文件夹ID，空字符串表示根目录
        "custom_part_size": 0,  # 自定义分片大小，0为自动
        "max_workers": 4,  # 并行上传/整理并发数
        "organize_source_id": "",  # 整理源目录ID
        "organize_target_id": "",  # 整理目标目录ID
        "strm_server": "",  # STRM 服务器地址，如 http://192.0.2.0:5010
        "strm_output_dir": "",  # STRM 文件输出目录
        "delete_after": False,  # 上传完成后删除云端文件
        "app_mode": False,  # 使用 Android App 协议栈伪装上传（绕过 PC 通道限制）
        "generate_strm": True,  # 是否在本地生成 STRM 文件（配合 media_tracker 时可关闭）
    },
    "naming": {
        "tv_show_format": "{show_name}/Season {season:02d}/{show_name} {season_episode} {quality_tags}",
        "movie_format": "{movie_name}{year_suffix}/{movie_name}{year_suffix} {quality_tags}",
        "anime_format": "{anime_name}/{season_name}/{anime_name} - S{season:02d}E{episode:02d} {quality_tags}",
        "simple_format": "{title} {quality_tags}",
    },
    "tmdb": {
        "api_key": "",
        "language": "zh-CN",
        "region": "CN",
        "retry_count": 3,
        "timeout": 30,
        "max_search_pages": 5,
        "rate_limit_per_sec": 35,
        "validate_concurrency": 10,
    },
    "processing": {
        "rename_only": False,
        "copy_mode": False,
        "delete_original": False,
        "delete_after_upload": False,
        "min_file_size": 0,
        "ignore_patterns": [],
        "upload_targets": "emos",
        "max_upload_workers": 3,  # 并行上传工作线程数
        # 上传前逐集查重：Emya 已有同级/更优版本时跳过上传（默认关闭）
        "resolution_dedup": False,
    },
    "hash_wash": {
        # 是否启用洗码（改动文件内容使哈希变化，绕过网盘秒传/去重）
        "enabled": False,
        # copy = 拷贝到临时目录再追加随机字节，原文件不动（PT 保种安全，但需额外磁盘空间）
        # inplace = 直接在原文件尾部追加（省空间，但会破坏下载器的完整性校验）
        "mode": "copy",
        # 追加的随机字节数范围（尾部垃圾字节不影响 MKV/MP4/TS 播放）
        "min_bytes": 1024,
        "max_bytes": 65536,
        # copy 模式的临时目录（相对 cwd）
        "temp_dir": "data/hash_wash",
        # 调试用：保留洗码后的临时副本不删除
        "keep_washed": False,
        # 洗码白名单过滤（逗号分隔，空=不限制；如 only_languages=zh 只洗国产剧）
        "only_languages": "",
        "only_media_types": "",
        "exclude_genres": "",
    },
    "rss_picker": {
        # RSS 洗版订阅池 + 影视订阅（默认关闭，不改变现有行为）
        "enabled": False,
        "dry_run": False,
        # NexusPHP 风格 PT 站点地址，如 https://pt.example.com（空=不抓取）
        "site_base_url": "",
        "poll_interval_min": 10,
        "pages": 8,
        "pre_compare_wait_hours": 0.5,
        "compare_window_hours": 6.0,
        "max_torrent_size_gb": 15.0,
        "max_tv_size_gb": 35.0,
        "max_movie_webdl_gb": 20.0,
        "exclude_bad_formats": True,
        "min_free_left_hours": 0.5,
        "max_partial_pack_gb": 150.0,
        "solo_excluded_delay_hours": 12.0,
        "min_seeders": 1,
        "exclude_groups": "",
        "pool_cap_gb": 100.0,
        "disk_reserve_gb": 15.0,
        "daily_download_budget_gb": 700.0,
        "domestic_prefer": "best",
        "domestic_delay_hours": 0.0,
        "foreign_delay_hours": 0.0,
        "rapid_probe_interval_hours": 0.0,
        "rapid_pressure_max_probes": 8,
        "pool_high_watermark_pct": 85.0,
        "min_rapid_wait_hours": 0.0,
        "comparing_pool_max_pct": 95.0,
        "min_seed_hours": 0.0,
        "foreign_hot_min_snatched": 5,
        "foreign_hot_delay_hours": 0.0,
        "pending_expire_hours": 48.0,
        "emya_dedup_enabled": True,
        "emya_api_url": "",
        "emya_api_key": "",
        "stall_abort_hours": 1.5,
        "min_dl_speed_kbps": 100.0,
        "save_path": "/downloads/rss_pool",
        "passkey": "",
        "cookie": "",
    },
    "logging": {
        "log_level": "INFO",
        "log_file": "",
        "console_log": True,
        "file_log": False,
    },
    "telegram": {"bot_token": "", "chat_id": ""},
    "llm_fallback": {"enabled": False, "max_concurrent": 2},
    "llm_provider_1": {
        "name": "",
        "api_url": "",
        "api_key": "",
        "model": "",
        "enabled": False,
        "weight": 1,
        "timeout": 30,
        "max_retries": 2,
        "max_tokens": 4096,
        "max_tokens_cap": 16384,
    },
    "llm_provider_2": {
        "name": "",
        "api_url": "",
        "api_key": "",
        "model": "",
        "enabled": False,
        "weight": 1,
        "timeout": 30,
        "max_retries": 2,
        "max_tokens": 4096,
        "max_tokens_cap": 16384,
    },
    "llm_provider_3": {
        "name": "",
        "api_url": "",
        "api_key": "",
        "model": "",
        "enabled": False,
        "weight": 1,
        "timeout": 30,
        "max_retries": 2,
        "max_tokens": 4096,
        "max_tokens_cap": 16384,
    },
    "guessit": {
        "enabled": True,  # 是否启用 GuessIt 增强识别
        "prefer_guessit": False,  # 是否优先使用 GuessIt 结果
    },
    "manual_rules": {
        "enabled": False,  # 是否启用手动规则
        "normalize_symbols": True,  # 是否归一化规则中的符号
        "rules": [],  # 手动规则列表
    },
    "downloaders": [],
    "emya_db": {
        "enabled": False,
        "host": "localhost",
        "port": 3306,
        "user": "root",
        "password": "",
        "database": "emya",
        "charset": "utf8mb4",
        "pool_size": 5,
        "max_overflow": 10,
        "pool_recycle": 3600,
        "default_user_id": 1,
        "default_tv_library": "电视剧",
        "default_movie_library": "电影",
    },
    "media_tracker": {
        "enabled": False,
        "host": "localhost",
        "port": 8082,
        "token": "",
        "reconnect_delay": 5,
        "app_mode": True,
        "max_concurrent": 3,  # 并发处理数，建议根据CPU核心数调整（推荐：CPU核心数 * 2）
        "max_queue_size": 10000,  # 队列最大容量，防止内存溢出
        # 推方向（把上传成功的信息推回 MediaTracker）的独立开关，默认关闭。
        # 与上方 enabled 无关：enabled 管 WS 收方向（接收 new_media 事件后秒传），
        # upload_enabled 管推方向（POST /api/upload），两者可单独开启。
        "upload_enabled": False,  # 是否在上传成功后推送文件信息到 media_tracker
        "upload_cloud": "139",  # 推给 MediaTracker 的 cloud 字段（存为 cloud_type）
        "upload_timeout": 30,  # 推送 Media Tracker 的单次请求超时（秒）
        "upload_max_retries": 3,  # 推送总尝试次数（>=1，含首次；Media Tracker 连 TMDB 不顺时重试用）
        "upload_retry_delay": 5.0,  # 每次重试之间的固定退避（秒）
        "upload_export_failures": True,  # 重试用尽仍失败时是否导出到 JSON 待手动补投
        "upload_failed_export_path": "data/media_tracker_failed.json",  # 失败清单文件路径
        "emya_import": False,  # 是否在秒传成功后触发 emya 入库（需同时启用 [emya_db]）
        "generate_strm": True,  # 是否在秒传后生成 STRM 文件（独立于 [yun139] generate_strm）
    },
    "auth": {
        "enabled": False,
        "username": "admin",
        "password": "admin",
    },
}


def get_default_config_path() -> str:
    if getattr(sys, "frozen", False):
        base_dir = os.path.dirname(sys.executable)
        return os.path.join(base_dir, "config.ini")
    candidates = [
        # 1. 当前工作目录下的 config.ini
        os.path.abspath("config.ini"),
        # 2. 项目根目录下的 config.ini (从 src/video_organizer/core 往上 3 级)
        os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..", "..", "config.ini")
        ),
        # 3. 旧版包内路径 (从 src/video_organizer/core 往上 1 级)
        os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "config.ini")),
    ]

    for p in candidates:
        if os.path.exists(p):
            return p

    # 若均不存在，默认使用项目根目录路径
    return candidates[1]


def load_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    """
    加载并验证配置文件

    Args:
        config_path: 配置文件路径，如果不提供则使用默认路径

    Returns:
        配置字典

    Raises:
        FileNotFoundError: 如果配置文件不存在
        ValueError: 如果配置无效
    """
    if not config_path:
        config_path = get_default_config_path()

    # 检查配置文件是否存在
    if not os.path.exists(config_path):
        logger.warning(f"配置文件不存在: {config_path}")
        # 创建默认配置目录
        os.makedirs(os.path.dirname(config_path), exist_ok=True)
        # 保存默认配置
        save_default_config(config_path)
        logger.info(f"已创建默认配置文件: {config_path}")

    config = configparser.ConfigParser()
    # 使用UTF-8编码读取配置文件，避免编码错误
    config.read(config_path, encoding="utf-8")

    # 转换为字典并验证
    config_dict = _config_to_dict(config)

    # 验证必要的配置项
    if not _validate_config(config_dict):
        raise ValueError("配置验证失败，请检查配置文件")

    return config_dict


def save_default_config(config_path: str) -> None:
    """
    保存默认配置到文件

    Args:
        config_path: 配置文件路径
    """
    config = configparser.ConfigParser()

    # 设置默认配置
    for section, options in DEFAULT_CONFIG.items():
        # 跳过列表类型的配置（如下载器），它们不能直接作为INI的一个节
        if not isinstance(options, dict):
            continue

        config[section] = {}
        for key, value in options.items():
            if isinstance(value, list):
                config[section][key] = ",".join(value)
            else:
                config[section][key] = str(value)

    # 写入配置文件
    with open(config_path, "w", encoding="utf-8") as f:
        config.write(f)


def _config_to_dict(config: configparser.ConfigParser) -> Dict[str, Any]:
    """
    将配置对象转换为字典，同时合并默认配置

    Args:
        config: 配置对象

    Returns:
        配置字典
    """
    config_dict = {}

    # 合并默认配置和用户配置
    for section, default_options in DEFAULT_CONFIG.items():
        config_dict[section] = default_options.copy()

        # 如果配置中有该节
        if section in config:
            for key, value in config[section].items():
                # 根据默认值类型转换
                if key in default_options:
                    if isinstance(default_options[key], bool):
                        config_dict[section][key] = config[section].getboolean(key)
                    elif isinstance(default_options[key], float):
                        config_dict[section][key] = config[section].getfloat(key)
                    elif isinstance(default_options[key], int):
                        config_dict[section][key] = config[section].getint(key)
                    elif isinstance(default_options[key], list):
                        # 对于 manual_rules.rules，稍后特殊处理
                        if section == "manual_rules" and key == "rules":
                            # 不在这里处理，稍后统一处理
                            pass
                        else:
                            config_dict[section][key] = [
                                item.strip()
                                for item in config[section].get(key, "").split(",")
                                if item.strip()
                            ]
                    elif isinstance(default_options[key], dict):
                        # 特殊处理字典类型，用于path_mappings配置
                        if key == "path_mappings":
                            mappings_str = config[section].get(key, "")
                            mappings = {}
                            if mappings_str:
                                for mapping in mappings_str.split(","):
                                    mapping = mapping.strip()
                                    if mapping:
                                        parts = mapping.split(":", 1)
                                        if len(parts) == 2:
                                            mappings[parts[0].strip()] = parts[
                                                1
                                            ].strip()
                            config_dict[section][key] = mappings
                        else:
                            config_dict[section][key] = config[section].get(key)
                    else:
                        # 对于字符串类型（如 api_key），直接从配置文件读取值
                        config_dict[section][key] = value
                else:
                    # 对于未知配置项，保留为字符串
                    config_dict[section][key] = value

    # 保留不在 DEFAULT_CONFIG 中的自定义节（如 downloader.xxx）
    for section in config.sections():
        if section not in DEFAULT_CONFIG:
            config_dict[section] = {}
            for key, value in config[section].items():
                config_dict[section][key] = value

    # 特殊处理 manual_rules 节中的规则配置
    if "manual_rules" in config_dict and "manual_rules" in config:
        rules_list = []
        manual_section = config["manual_rules"]

        # 方式1：如果配置了 rules 键（用 | 分隔的规则字符串）
        if "rules" in manual_section:
            rules_str = manual_section.get("rules", "")
            if rules_str:
                for rule_str in rules_str.split("|"):
                    rule_str = rule_str.strip()
                    if rule_str:
                        rules_list.append({"rule": rule_str, "enabled": True})

        # 方式2：收集所有 rule 开头的键（rule1, rule2, ...）
        for k, v in manual_section.items():
            if k.startswith("rule") and k != "rules" and k != "enabled":
                rule_str = v.strip()
                if rule_str:
                    rules_list.append({"rule": rule_str, "enabled": True})

        # 更新 rules 列表
        config_dict["manual_rules"]["rules"] = rules_list
        if rules_list:
            logger.info(f"从配置文件加载了 {len(rules_list)} 条手动规则")

    # 特殊处理命名规则
    if "naming" in config_dict:
        config_dict["naming_rules"] = {
            "tv_show": config_dict["naming"].pop("tv_show_format"),
            "movie": config_dict["naming"].pop("movie_format"),
            "anime": config_dict["naming"].pop("anime_format"),
            "simple": config_dict["naming"].pop("simple_format"),
        }

    # 特殊处理下载器配置
    config_dict["downloaders"] = []
    for section in config.sections():
        if section.startswith("downloader."):
            downloader_config = {}
            # 从section名称中提取下载器类型（例如：downloader.aria2 -> aria2）
            downloader_type = section.split(".")[1] if "." in section else ""
            downloader_config["type"] = downloader_type
            for key, value in config[section].items():
                downloader_config[key] = value
            config_dict["downloaders"].append(downloader_config)

    return config_dict


def _validate_config(config: Dict[str, Any]) -> bool:
    """
    验证配置有效性

    Args:
        config: 配置字典

    Returns:
        配置是否有效
    """
    is_valid = True

    # 验证监控配置
    if "monitoring" in config:
        # 对于输出目录，不再强制验证，因为我们现在使用下载器监控模式
        output_dir = config["monitoring"].get("output_dir", "")
        if not output_dir:
            logger.info("输出目录未配置，当前使用下载器监控模式")
        elif not os.path.exists(output_dir):
            # 尝试创建输出目录
            try:
                os.makedirs(output_dir)
                logger.info(f"已创建输出目录: {output_dir}")
            except Exception as e:
                logger.info(f"创建输出目录失败: {e}，当前使用下载器监控模式")

        # 对于监控目录，不再强制验证，因为我们现在使用下载器监控
        watch_dir = config["monitoring"].get("watch_dir", "")
        if not watch_dir:
            logger.info("监控目录未配置，当前使用下载器监控模式")
        elif not os.path.exists(watch_dir):
            logger.info(f"监控目录不存在: {watch_dir}，当前使用下载器监控模式")

    # 验证TMDB API密钥
    # 说明：此处仅检查当前这份 INI 文件中的 api_key。开发环境下 load_config 的
    # 默认路径是 src/video_organizer/config.ini（通常是空模板），而实际使用的配置
    # 往往在项目根目录的 config.ini 中（含真实密钥）。因此文件为空不等于最终不可用，
    # 降级为 debug 避免误报警；真实的 TMDB 可用性由 TMDBClient 初始化时判断。
    if "tmdb" in config:
        api_key = config["tmdb"].get("api_key", "")
        if not api_key:
            logger.debug(
                "TMDB API密钥未在本配置文件中设置（实际配置可能在其它 config.ini 中提供），"
                "届时元数据刮削将不可用"
            )

    # 验证命名规则
    if "naming_rules" in config:
        for rule_type, rule in config["naming_rules"].items():
            if not rule:
                logger.error(f"命名规则 {rule_type} 不能为空")
                is_valid = False

    return is_valid


def update_config(
    config_dict: Dict[str, Any], config_path: Optional[str] = None
) -> None:
    """
    更新配置文件

    Args:
        config_dict: 配置字典
        config_path: 配置文件路径
    """
    if not config_path:
        config_path = get_default_config_path()

    config = configparser.ConfigParser()

    # 转换字典为配置对象
    for section, options in config_dict.items():
        if not isinstance(options, dict):
            continue
        # 特殊处理naming_rules
        if section == "naming_rules":
            if "naming" not in config:
                config["naming"] = {}
            for key, value in options.items():
                config["naming"][f"{key}_format"] = value
        else:
            config[section] = {}
            for key, value in options.items():
                # manual_rules.rules 由下面的 ruleN 写回，跳过
                if section == "manual_rules" and key == "rules":
                    continue
                if isinstance(value, list):
                    try:
                        config[section][key] = ",".join(value)
                    except TypeError:
                        config[section][key] = json.dumps(value, ensure_ascii=False)
                elif isinstance(value, dict):
                    config[section][key] = json.dumps(value, ensure_ascii=False)
                else:
                    config[section][key] = str(value)

    # 写回 manual_rules.rules 为 rule1, rule2, ... 条目
    manual_rules = config_dict.get("manual_rules", {})
    rules_list = manual_rules.get("rules", [])
    if isinstance(rules_list, list) and "manual_rules" in config:
        rule_idx = 1
        for rule_entry in rules_list:
            if isinstance(rule_entry, dict):
                rule_text = rule_entry.get("rule", "").strip()
                if rule_text:
                    config["manual_rules"][f"rule{rule_idx}"] = rule_text
                    rule_idx += 1

    # 写回 downloader.xxx 节（从 config_dict 中的 dict 键直接写入）
    for section_name in list(config_dict.keys()):
        if section_name.startswith("downloader."):
            options = config_dict[section_name]
            if not isinstance(options, dict):
                continue
            config[section_name] = {}
            for key, value in options.items():
                config[section_name][key] = str(value)

    # 保存配置文件
    parent_dir = os.path.dirname(config_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    with open(config_path, "w", encoding="utf-8") as f:
        config.write(f)
