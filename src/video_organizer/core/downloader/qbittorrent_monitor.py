"""qBittorrent 下载监控器"""

import os
import re
import json
import shutil
import urllib.parse
import time
import logging
import threading
import requests
from pathlib import Path
from typing import Optional, Callable, Dict, Any, List
from collections import defaultdict

from .base import DownloaderMonitor, decode_file_path

logger = logging.getLogger(__name__)


class QBittorrentMonitor(DownloaderMonitor):
    """
    Monitor for qBittorrent downloader.
    """

    _SUBTITLE_EXTS = (".srt", ".ass", ".ssa", ".sub", ".vtt")

    @classmethod
    def _is_video_filename(cls, file_name: str, supported_extensions) -> bool:
        low = str(file_name or "").lower()
        return low.endswith(supported_extensions) and not low.endswith(cls._SUBTITLE_EXTS)

    def __init__(
        self,
        callback: Callable[[str], None],
        rpc_url: str = "http://localhost:8080/api/v2",
        username: str = "admin",
        password: str = "adminadmin",
        supported_extensions: tuple = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".strm"),
        path_mappings: Optional[Dict[str, str]] = None,
    ):
        """
        Initialize the qBittorrent monitor.

        Args:
            callback: Callback function to call when a download is completed.
            rpc_url: RPC URL of the qBittorrent instance.
            username: Username for qBittorrent web UI.
            password: Password for qBittorrent web UI.
            supported_extensions: Tuple of supported file extensions.
            path_mappings: 路径映射字典，将下载器返回的路径映射到主机实际路径
        """
        super().__init__(callback)
        self.rpc_url = rpc_url
        self.username = username
        self.password = password
        self.supported_extensions = supported_extensions
        self.path_mappings = path_mappings or {}
        self.session = requests.Session()  # 使用 Session 管理 Cookie
        self._processed_torrents = set()  # 存储已处理的种子哈希，避免重复处理
        self._processed_files = set()  # 存储已处理的文件路径，避免重复回调同一文件
        self._upload_completed_files = set()  # 存储真正上传完成的文件路径，用于判定是否可删种子
        self._file_tags_map = {}  # file_path -> qB 种子标签（供订阅直传/洗码策略读取）
        # ---- 下载守卫（全部默认关闭，由 factory 从 [downloader.qbittorrent] 配置注入）----
        self.disk_free_guard_gb = 0.0  # 磁盘水位守卫（GB），0=禁用
        self.disk_guard_paths = ""  # 磁盘守卫检查路径（逗号分隔），空=路径映射目标 + 根目录
        self._disk_guard_low = False  # 磁盘低水位状态（去抖）
        self.max_torrent_size_gb = 0.0  # 体积守卫上限（GB），0=禁用
        self.size_guard_save_paths = ""  # 守卫作用范围（逗号分隔的 save_path 前缀），空=全部
        self.size_guard_auto_start = False  # 体积合规的暂停种子是否自动放行（默认否，避免启动用户手动暂停的种子）
        self.episode_dup_guard = False  # 集级查重守卫开关
        self._episode_key_cache = {}  # hash -> (season, episode, 剧名指纹)
        self._episode_decisions = {}  # hash -> pass/deleted
        self._episode_history_keys = []  # 已完成任务的剧集键列表
        self._episode_history_ts = 0.0  # 历史缓存时间戳（60s 节流）
        self.stall_guard_hours = 0.0  # 停滞超时守卫（小时），0=禁用
        self.stall_guard_min_speed_kbps = 100.0  # 最低有效速度阈值(KB/s)，低于此速度视为停滞
        self._stall_track = {}  # hash -> {"progress": float, "ts": float} 停滞跟踪
        self.year_guard_year = 0  # 年份守卫（最新更新/上映年份），0=禁用
        self.year_guard_size_exempt_bytes = 0  # 年份守卫体积豁免（≤该值不看年份），0=不豁免
        self.tmdb_api_key = ""  # 年份守卫查 TMDB 用，空=年份守卫不判定（放行）
        self.tmdb_base_url = "https://api.themoviedb.org/3"
        self._year_cache = {}  # 剧名指纹 -> (verdict, ts) 24h 缓存
        self._year_decisions = {}  # hash -> pass/deleted
    
    def _apply_path_mapping(self, file_path: str) -> str:
        """
        应用路径映射，将 qBittorrent 返回的路径转换为本地实际路径
        
        Args:
            file_path: qBittorrent 返回的原始路径
            
        Returns:
            str: 映射后的本地路径
        """
        if not self.path_mappings:
            return file_path
        
        # 标准化路径进行比较
        normalized_path = file_path.replace("\\", "/")
        
        # 查找最长的匹配前缀
        longest_match = ""
        for prefix in self.path_mappings.keys():
            norm_prefix = prefix.replace("\\", "/")
            if normalized_path.startswith(norm_prefix):
                if len(norm_prefix) > len(longest_match):
                    longest_match = norm_prefix
        
        if longest_match:
            # 找到原始前缀（保留原始大小写）
            original_prefix = longest_match
            for prefix in self.path_mappings.keys():
                if prefix.replace("\\", "/") == longest_match:
                    original_prefix = prefix
                    break
            
            mapped_path = normalized_path.replace(
                longest_match, 
                self.path_mappings[original_prefix].replace("\\", "/"), 
                1
            )
            # 标准化路径分隔符
            return os.path.normpath(mapped_path)
        
        return file_path

    def start(self):
        """
        Start monitoring qBittorrent for completed downloads.
        """
        # 尝试登录
        if not self._login():
            logger.error("Failed to login to qBittorrent, cannot start monitor")
            return

        self.running = True
        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self.monitor_thread.start()
        logger.info(f"Started qBittorrent monitor with RPC URL: {self.rpc_url}")

    def stop(self):
        """
        Stop monitoring qBittorrent.
        """
        self.running = False
        if self.monitor_thread:
            self.monitor_thread.join()
        logger.info("Stopped qBittorrent monitor")

    def is_connected(self) -> bool:
        """
        Check if connected to qBittorrent Web UI.

        Returns:
            bool: True if connected, False otherwise.
        """
        try:
            # 尝试获取应用版本信息
            url = f"{self.rpc_url}/app/version"
            response = self.session.get(url, timeout=30)
            return response.status_code == 200
        except Exception as e:
            logger.error(f"Failed to connect to qBittorrent: {e}")
            return False

    def remove_download(self, file_path: str) -> bool:
        """
        从 qBittorrent 中删除指定文件的种子任务 (只有当所有视频都处理完后才真正执行)

        Args:
            file_path: 文件路径 (可能是主机映射后的路径)

        Returns:
            bool: 触发了检查动作返回 True，如果真正执行了删除也返回 True
        """
        try:
            # 获取所有已完成的种子
            completed_torrents = self._get_completed_torrents()

            # 标准化输入路径
            norm_input_path = os.path.normpath(file_path).lower()

            # 查找包含该文件的种子
            target_torrent = None
            for torrent in completed_torrents:
                save_path = torrent.get("save_path", "")
                files = self._get_torrent_files(torrent["hash"])

                for f in files:
                    # 组合完整路径进行比对
                    f_name = f["name"]
                    full_torrent_file_path = os.path.normpath(
                        os.path.join(save_path, f_name)
                    ).lower()

                    # 匹配逻辑：绝对路径一致，或者输入路径是以种子内文件路径结尾的（处理映射点差异）
                    if (
                        full_torrent_file_path == norm_input_path
                        or norm_input_path.endswith(os.path.normpath(f_name).lower())
                    ):
                        target_torrent = torrent
                        break
                if target_torrent:
                    break

            if not target_torrent:
                logger.debug(f"在 qBittorrent 中未找到对应文件的任务: {file_path}")
                return False

            torrent_hash = target_torrent["hash"]

            # 标记当前文件已上传完成（使用标准化路径）
            norm_input_path = os.path.normpath(file_path).lower()
            self._upload_completed_files.add(norm_input_path)

            # 检查种子内是否还有其他待处理的视频文件
            all_files = self._get_torrent_files(torrent_hash)
            remaining_videos = []

            for f in all_files:
                f_name = f["name"]
                # 检查是否是视频文件（排除字幕，避免影响多文件包删种判定）
                if self._is_video_filename(f_name, self.supported_extensions):
                    f_full_path = str(
                        Path(os.path.join(target_torrent.get("save_path", ""), f_name))
                    )

                    # 检查文件是否实际存在（区分"未下载"和"未处理"）——
                    # save_path 是下载器视角路径，须映射到本地后再检查
                    local_f_path = self._apply_path_mapping(f_full_path)
                    if not os.path.exists(local_f_path):
                        # 文件未下载，跳过检查
                        continue

                    # 检查该文件是否已上传完成（兼容下载器视角与本地视角两种路径域）
                    norm_f_full = os.path.normpath(f_full_path).lower()
                    norm_f_local = os.path.normpath(local_f_path).lower()
                    if (
                        norm_f_full not in self._upload_completed_files
                        and norm_f_local not in self._upload_completed_files
                    ):
                        remaining_videos.append(f_name)

            if remaining_videos:
                logger.info(
                    f"种子 {torrent_hash} 仍有 {len(remaining_videos)} 个视频未处理完毕，将种子暂时保留在下载器中。剩余: {remaining_videos[:2]}..."
                )
                return False  # 返回 False，外层处理器将不会打印"已从下载器中删除"

            # 所有视频都已上传处理完毕：若是订阅池种子且未达最低保种时长，则转入保种阶段暂不删文件
            if self._is_picker_managed(target_torrent):
                min_seed_h = self._get_picker_min_seed_hours()
                if min_seed_h > 0:
                    base_ts = float(target_torrent.get("completion_on") or target_torrent.get("added_on") or 0)
                    seed_age_h = ((time.time() - base_ts) / 3600.0) if base_ts > 0 else 0.0
                    if seed_age_h < min_seed_h:
                        self._mark_picker_seeding(torrent_hash)
                        self._processed_torrents.add(torrent_hash)
                        logger.info(
                            f"🌱 种子视频已全部上传，保留挂机做种 ({seed_age_h:.1f}h / {min_seed_h:.1f}h): {target_torrent.get('name')} ({torrent_hash})"
                        )
                        return False

            # 所有视频都已处理，执行删除
            delete_url = f"{self.rpc_url}/torrents/delete"
            data = {"hashes": torrent_hash, "deleteFiles": "true"}

            response = self.session.post(delete_url, data=data, timeout=30)
            if response.status_code == 200:
                logger.info(
                    f"🎉 种子内所有视频已处理完毕，已删除 qBittorrent 任务: {target_torrent.get('name')} ({torrent_hash})"
                )
                return True
            else:
                logger.warning(
                    f"从 qBittorrent 删除任务失败: {torrent_hash}, 状态码: {response.status_code}"
                )
                return False

        except Exception as e:
            logger.error(f"从 qBittorrent 清理任务时发生错误: {e}")
            return False

    def force_remove_download(self, file_path: str) -> bool:
        """
        强制从 qBittorrent 中删除种子任务及其文件 (用于文件删除失败时的清理)

        Args:
            file_path: 文件路径 (可能是主机映射后的路径)

        Returns:
            bool: 是否成功删除
        """
        try:
            # 获取所有种子 (包括未完成的)
            url = f"{self.rpc_url}/torrents/info"
            response = self.session.get(url, timeout=30)

            if response.status_code != 200:
                logger.error(f"获取种子列表失败: {response.status_code}")
                return False

            all_torrents = response.json()

            # 标准化输入路径
            norm_input_path = os.path.normpath(file_path).lower()

            # 查找包含该文件的种子
            target_torrent = None
            for torrent in all_torrents:
                save_path = torrent.get("save_path", "")
                files = self._get_torrent_files(torrent["hash"])

                for f in files:
                    f_name = f["name"]
                    full_torrent_file_path = os.path.normpath(
                        os.path.join(save_path, f_name)
                    ).lower()

                    if (
                        full_torrent_file_path == norm_input_path
                        or norm_input_path.endswith(os.path.normpath(f_name).lower())
                    ):
                        target_torrent = torrent
                        break
                if target_torrent:
                    break

            if not target_torrent:
                logger.debug(f"在 qBittorrent 中未找到对应文件的任务: {file_path}")
                return False

            torrent_hash = target_torrent["hash"]
            torrent_name = target_torrent.get("name", "")
            self._upload_completed_files.add(norm_input_path)

            # 检查种子内是否还有其他待处理的视频文件
            all_files = self._get_torrent_files(torrent_hash)
            remaining_videos = []

            for f in all_files:
                f_name = f["name"]
                if self._is_video_filename(f_name, self.supported_extensions):
                    f_full_path = str(
                        Path(os.path.join(target_torrent.get("save_path", ""), f_name))
                    )

                    # save_path 是下载器视角路径，须映射到本地后再检查存在性
                    local_f_path = self._apply_path_mapping(f_full_path)
                    if not os.path.exists(local_f_path):
                        # 文件未下载，跳过检查
                        continue

                    norm_f_full = os.path.normpath(f_full_path).lower()
                    norm_f_local = os.path.normpath(local_f_path).lower()
                    if (
                        norm_f_full not in self._upload_completed_files
                        and norm_f_local not in self._upload_completed_files
                    ):
                        remaining_videos.append(f_name)

            # 如果还有其他视频待处理，不能强制删除整个种子
            if remaining_videos:
                logger.info(
                    f"种子 {torrent_name} 仍有 {len(remaining_videos)} 个视频待处理，不执行强制删除。剩余: {remaining_videos[:3]}..."
                )
                return False

            # 所有视频都已处理，执行删除 (包含文件)
            delete_url = f"{self.rpc_url}/torrents/delete"
            data = {"hashes": torrent_hash, "deleteFiles": "true"}
            response = self.session.post(delete_url, data=data, timeout=30)

            if response.status_code == 200:
                logger.info(
                    f"已强制删除 qBittorrent 任务及文件: {torrent_name} ({torrent_hash})"
                )
                return True
            else:
                logger.warning(
                    f"强制删除 qBittorrent 任务失败: {torrent_hash}, 状态码: {response.status_code}"
                )
                return False

        except Exception as e:
            logger.error(f"强制从 qBittorrent 删除任务时发生错误: {e}")
            return False

    def pause_torrent_for_file(self, file_path: str) -> bool:
        """
        暂停包含该文件的种子，以释放文件句柄 (用于处理文件被占用的问题)

        Args:
            file_path: 文件路径

        Returns:
            bool: 是否成功暂停了种子
        """
        try:
            # 获取所有种子
            url = f"{self.rpc_url}/torrents/info"
            response = self.session.get(url, timeout=30)

            if response.status_code != 200:
                return False

            all_torrents = response.json()
            norm_input_path = os.path.normpath(file_path).lower()

            # 查找种子
            for torrent in all_torrents:
                # 只暂停正在做种的种子
                if torrent.get("state") not in ["uploading", "stalledUP", "forcedUP"]:
                    continue

                save_path = torrent.get("save_path", "")
                try:
                    files = self._get_torrent_files(torrent["hash"])
                except Exception:
                    continue

                for f in files:
                    f_name = f["name"]
                    full_path = os.path.normpath(
                        os.path.join(save_path, f_name)
                    ).lower()

                    if full_path == norm_input_path or norm_input_path.endswith(
                        os.path.normpath(f_name).lower()
                    ):
                        # 找到目标种子，暂停它
                        torrent_hash = torrent["hash"]
                        pause_url = f"{self.rpc_url}/torrents/pause"
                        data = {"hashes": torrent_hash}
                        pause_response = self.session.post(
                            pause_url, data=data, timeout=30
                        )

                        if pause_response.status_code == 200:
                            logger.info(
                                f"已暂停种子以释放文件句柄: {torrent.get('name')} ({torrent_hash})"
                            )
                            return True
                        break

            return False
        except Exception as e:
            logger.error(f"暂停种子时发生错误: {e}")
            return False

    def _disk_guard_check(self) -> None:
        """
        磁盘水位守卫：剩余空间低于 disk_free_guard_gb 暂停全部下载任务
        （打 disk-paused 标签），回升至下限+5G 自动恢复。0 = 禁用。
        """
        if self.disk_free_guard_gb <= 0:
            return
        try:
            check_paths = [x.strip() for x in str(getattr(self, "disk_guard_paths", "") or "").split(",") if x.strip()]
            if not check_paths:
                check_paths = [str(v) for v in (self.path_mappings or {}).values()] + ["/"]
            candidates_gb = []
            for p in check_paths:
                if os.path.exists(p):
                    candidates_gb.append(shutil.disk_usage(p).free / (1024 ** 3))
            free_gb = min(candidates_gb) if candidates_gb else shutil.disk_usage("/").free / (1024 ** 3)
        except Exception as e:
            logger.debug(f"[磁盘守卫] 磁盘检查失败: {e}")
            return

        if free_gb < self.disk_free_guard_gb:
            if not self._disk_guard_low:
                self._disk_guard_low = True
                logger.warning(
                    f"[磁盘守卫] 剩余 {free_gb:.1f}G 低于 {self.disk_free_guard_gb:.0f}G，"
                    f"暂停全部下载任务（恢复水位 {self.disk_free_guard_gb + 5:.0f}G）"
                )
            try:
                torrents = self._get_completed_torrents()
                actives = [
                    t for t in torrents
                    if t.get("state") in (
                        "downloading", "stalledDL", "queuedDL", "metaDL", "forcedDL",
                    )
                ]
                if actives:
                    hashes = "|".join(t["hash"] for t in actives)
                    self.session.post(
                        f"{self.rpc_url}/torrents/addTags",
                        data={"hashes": hashes, "tags": "disk-paused"},
                        timeout=30,
                    )
                    stop_resp = None
                    for ep in ("stop", "pause"):
                        stop_resp = self.session.post(
                            f"{self.rpc_url}/torrents/{ep}",
                            data={"hashes": hashes},
                            timeout=30,
                        )
                        if stop_resp.status_code == 200:
                            break
                    if stop_resp is not None and stop_resp.status_code == 200:
                        logger.warning(f"[磁盘守卫] 已暂停 {len(actives)} 个新增/恢复的下载任务（剩余 {free_gb:.1f}G）")
                    else:
                        code = stop_resp.status_code if stop_resp is not None else "None"
                        logger.error(f"[磁盘守卫] 暂停下载任务失败 HTTP={code}")
            except Exception as e:
                logger.warning(f"[磁盘守卫] 暂停下载任务失败: {e}")
        elif self._disk_guard_low and free_gb > self.disk_free_guard_gb + 5:
            self._disk_guard_low = False
            logger.info(f"[磁盘守卫] 剩余 {free_gb:.1f}G 已回升，恢复被暂停的下载任务")
            try:
                response = self.session.get(
                    f"{self.rpc_url}/torrents/info",
                    params={"tag": "disk-paused"},
                    timeout=30,
                )
                response.raise_for_status()
                paused = response.json()
                if paused:
                    hashes = "|".join(t["hash"] for t in paused)
                    for ep in ("start", "resume"):
                        r = self.session.post(
                            f"{self.rpc_url}/torrents/{ep}",
                            data={"hashes": hashes},
                            timeout=30,
                        )
                        if r.status_code == 200:
                            break
                    self.session.post(
                        f"{self.rpc_url}/torrents/removeTags",
                        data={"hashes": hashes, "tags": "disk-paused"},
                        timeout=30,
                    )
                    logger.info(f"[磁盘守卫] 已恢复 {len(paused)} 个下载任务")
            except Exception as e:
                logger.warning(f"[磁盘守卫] 恢复下载任务失败: {e}")


    # ---- 集级查重守卫：同剧同集只保留最早到达的版本 ----
    _EPISODE_TECH_STOP = {
        "web", "dl", "webdl", "webrip", "bluray", "bdrip", "hdtv", "hdrip",
        "hevc", "avc", "hdr", "hdr10", "dv", "dovi", "hlg", "sdr", "bit",
        "nf", "friday", "maxplus", "iq", "dsnp", "hmax", "amzn", "cr",
        "disney", "mewatch", "ubi", "chs", "cht", "complete", "multi",
        "audios", "audio", "dual", "repack", "proper", "season", "remux",
        "uhd", "fps", "ubweb", "qhstudio", "ailmweb", "adweb", "colaweb",
        "tptv", "ubits", "hd", "sd", "fhd", "peak", "if", "nfweb",
        "hdrvivid", "vision", "dolby",
    }
    _EPISODE_TECH_PREFIX = re.compile(
        r"(?i)^(?:s|ddp|dd|fps|av3a|avc|hevc|h26[45]|x26[45]|aac|ac3|dts|truehd|atmos|mp3|opus|flac)\d*$"
    )

    def _norm_show_title(self, text: str) -> set:
        """提取剧名指纹：剥离集号/季词/音轨规格后，中文连续串 + 英文连接串"""
        s = str(text or "")
        s = re.sub(r"\.[A-Za-z0-9]{2,4}$", "", s)
        s = re.sub(r"(?i)[Ss]\d{1,2}[\s\.\-_]?[Ee]\d{1,4}(?:-\d{1,4})?", " ", s)
        s = re.sub(r"(?i)\b\d{1,2}x\d{1,4}\b", " ", s)
        s = re.sub(r"第[0-9一二三四五六七八九十百零]{1,3}[季部期]", " ", s)
        s = s.replace("[", " ").replace("]", " ").replace("(", " ").replace(")", " ")
        s = re.sub(r"(?i)\b\d{3,4}[pi]\b", " ", s)
        cns = set(re.findall(r"[\u4e00-\u9fff]{2,}", s))
        tokens = re.findall(r"[A-Za-z][A-Za-z0-9]*", s.lower())
        kept = [
            t for t in tokens
            if t not in self._EPISODE_TECH_STOP
            and not t.isdigit()
            and not self._EPISODE_TECH_PREFIX.match(t)
        ]
        fps = set(cns)
        if kept:
            fps.add("".join(kept))
        return fps

    @staticmethod
    def _extract_sxxexx(name: str):
        m = re.search(r"[Ss](\d{1,2})[\.\s_\-]?[Ee](\d{1,4})", str(name or ""))
        if m:
            return int(m.group(1)), int(m.group(2))
        m = re.search(r"(?i)\b(\d{1,2})x(\d{1,4})\b", str(name or ""))
        if m:
            return int(m.group(1)), int(m.group(2))
        return None

    def _torrent_episode_key(self, torrent: dict):
        """解析种子内最大视频文件的 (season, episode, 剧名指纹)；不可解析返回 None"""
        h = torrent.get("hash")
        if not h:
            return None
        if h in self._episode_key_cache:
            return self._episode_key_cache[h]
        key = None
        try:
            files = self._get_torrent_files(h)
            videos = [
                f for f in (files or [])
                if os.path.splitext(str(f.get("name", "")).lower())[1].lower()
                in tuple(self.supported_extensions)
            ]
            if videos:
                biggest = max(videos, key=lambda f: int(f.get("size", 0) or 0))
                fn = os.path.basename(str(biggest.get("name", "")))
                se = self._extract_sxxexx(fn)
                fps = self._norm_show_title(fn)
                if se and fps:
                    key = (se[0], se[1], frozenset(fps))
        except Exception as e:
            logger.debug(f"[集级查重] 解析种子失败 {str(h)[:8]}: {e}")
        self._episode_key_cache[h] = key
        return key

    def _torrent_file_episode_keys(self, torrent: dict):
        """返回种子内各视频文件的剧集键列表（同集去重），用于多文件季包判定"""
        h = torrent.get("hash")
        if not h:
            return ()
        cache_key = ("multi", h)
        if cache_key in self._episode_key_cache:
            return self._episode_key_cache[cache_key]
        keys = []
        seen = set()
        show_fps = self._norm_show_title(torrent.get("name", ""))
        try:
            files = self._get_torrent_files(h)
            videos = [
                f for f in (files or [])
                if os.path.splitext(str(f.get("name", "")).lower())[1].lower()
                in tuple(self.supported_extensions)
            ]
            for f in videos:
                fn = os.path.basename(str(f.get("name", "")))
                se = self._extract_sxxexx(fn)
                if not se or (se[0], se[1]) in seen:
                    continue
                seen.add((se[0], se[1]))
                fps = show_fps or self._norm_show_title(fn)
                if fps:
                    keys.append((se[0], se[1], frozenset(fps)))
        except Exception as e:
            logger.debug(f"[集级查重] 解析种子文件失败 {str(h)[:8]}: {e}")
        result = tuple(keys)
        self._episode_key_cache[cache_key] = result
        return result

    @staticmethod
    def _key_matches(a, b) -> bool:
        if not a or not b:
            return False
        return a[0] == b[0] and a[1] == b[1] and bool(a[2] & b[2])

    def _load_completed_episode_keys(self):
        """加载已完成任务的剧集键（60 秒节流）"""
        now = time.time()
        if now - self._episode_history_ts < 60:
            return
        self._episode_history_ts = now
        keys = []
        try:
            import sqlite3
            db_path = ""
            for cand in (
                "/app/data/video_organizer.db",
                "/app/src/video_organizer/data/video_organizer.db",
                "data/video_organizer.db",
                "src/video_organizer/data/video_organizer.db",
            ):
                if os.path.exists(cand):
                    db_path = cand
                    break
            if db_path:
                conn = sqlite3.connect(db_path, timeout=10)
                cur = conn.cursor()
                cur.execute(
                    "SELECT file_path FROM task_history WHERE status='completed' "
                    "AND start_time >= datetime('now', '-30 days')"
                )
                for (fp,) in cur.fetchall():
                    fn = os.path.basename(fp or "")
                    se = self._extract_sxxexx(fn)
                    if se:
                        keys.append((se[0], se[1], frozenset(self._norm_show_title(fn))))
                conn.close()
        except Exception as e:
            logger.debug(f"[集级查重] 读取任务历史失败: {e}")
        self._episode_history_keys = keys

    def _delete_dup_torrent(self, torrent: dict, reason: str):
        name = torrent.get("name", "unknown")
        try:
            r = self.session.post(
                f"{self.rpc_url}/torrents/delete",
                data={"hashes": torrent["hash"], "deleteFiles": "true"},
                timeout=30,
            )
            if r.status_code == 200:
                logger.info(f"[集级查重] {reason}，删除种子及文件（不下载）: {name}")
                self._episode_decisions[torrent["hash"]] = "deleted"
            else:
                logger.warning(f"[集级查重] 删除失败 状态码 {r.status_code}: {name}")
        except Exception as e:
            logger.warning(f"[集级查重] 删除异常 {name}: {e}")

    def _episode_dup_check(self, torrent: dict, snapshot: list) -> str:
        """同剧同集已有更早版本（已完成或队列中更早到达）→ 删除当前未完成种子"""
        if not self.episode_dup_guard:
            return "pass"
        if torrent.get("progress", 0) >= 1:
            return "pass"
        if not self._is_size_guarded(torrent.get("save_path", "")):
            return "pass"
        h = torrent.get("hash")
        if not h:
            return "pass"
        if h in self._episode_decisions:
            return self._episode_decisions[h]
        file_keys = self._torrent_file_episode_keys(torrent)
        if not file_keys:
            self._episode_decisions[h] = "pass"
            return "pass"

        self._load_completed_episode_keys()
        hist = self._episode_history_keys
        missing = [
            k for k in file_keys
            if not any(self._key_matches(k, hk) for hk in hist)
        ]
        if not missing:
            self._delete_dup_torrent(
                torrent,
                "全部剧集均已入库/已处理" if len(file_keys) > 1 else "同集已入库/已处理",
            )
            return "deleted"

        if len(file_keys) > 1:
            self._episode_decisions[h] = "pass"
            return "pass"

        key = file_keys[0]
        added = float(torrent.get("added_on", 0) or 0)
        for other in snapshot:
            oh = other.get("hash")
            if not oh or oh == h:
                continue
            okeys = self._torrent_file_episode_keys(other)
            if len(okeys) > 1:
                continue
            if not okeys or not self._key_matches(key, okeys[0]):
                continue
            oadded = float(other.get("added_on", 0) or 0)
            if oadded < added or (oadded == added and str(oh) < str(h)):
                self._delete_dup_torrent(torrent, f"同集已有更早种子 {str(oh)[:8]}")
                return "deleted"

        self._episode_decisions[h] = "pass"
        return "pass"

    @staticmethod
    def _extract_english_title_from_path(file_path: str) -> str:
        """从 PT 文件名提取英文标题（剥离中文方括号与技术段）"""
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

    # ---- 年份守卫：只放行 year_guard_year 年活跃的剧集 / 该年上映的电影 ----
    def _parse_guard_title(self, name: str):
        """从种子名提取 (中文标题集, 英文标题, 标题年份)"""
        s = str(name or "")
        bracket_cn = set(re.findall(r"[\u4e00-\u9fff]{2,}", " ".join(re.findall(r"\[([^\]]*)\]", s))))
        no_bracket = re.sub(r"\[[^\]]*\]", " ", s)
        stem = os.path.splitext(no_bracket)[0]
        ym = re.search(r"(19|20)\d{2}", stem)
        title_year = ym.group(0) if ym else ""
        eng = self._extract_english_title_from_path(stem)
        return bracket_cn, eng, title_year

    def _tmdb_year_verdict(self, cn_titles, eng_title, title_year, has_ep_evidence=False) -> str:
        """TMDB 判定：'pass'=目标年活跃/上映, 'block'=老内容, 'unknown'=剧集查不到（放行）
        电影查不到按 block 处理（老电影是流量大头，宁缺勿滥）"""
        year = str(self.year_guard_year)

        def _get(path, params):
            p = dict(params)
            p["api_key"] = self.tmdb_api_key
            url = f"{self.tmdb_base_url}{path}?" + urllib.parse.urlencode(p)
            resp = self.session.get(url, timeout=10)
            resp.raise_for_status()
            return resp.json()

        try:
            # 1. 剧集搜索（中文名 → 英文名，标题年份辅助）
            candidates = []
            queries = [c for c in cn_titles if c] + ([eng_title] if eng_title else [])
            for q in queries:
                params = {"query": q, "language": "zh-CN"}
                if title_year:
                    params["first_air_date_year"] = title_year
                try:
                    candidates = _get("/search/tv", params).get("results", []) or candidates
                except Exception:
                    candidates = []
                if candidates:
                    break
            if candidates:
                tid = candidates[0]["id"]
                if title_year:
                    for r in candidates:
                        if (r.get("first_air_date") or "")[:4] == title_year:
                            tid = r["id"]
                            break
                d = _get(f"/tv/{tid}", {"language": "zh-CN"})
                last = (d.get("last_episode_to_air") or {}).get("air_date") or ""
                nxt = (d.get("next_episode_to_air") or {}).get("air_date") or ""
                # seasons[-1].air_date 反映最新季首播（新季集级数据常滞后于 TMDB）
                seasons = d.get("seasons") or []
                latest_season_air = ""
                if seasons:
                    latest_season_air = (seasons[-1] or {}).get("air_date") or ""
                latest = max(
                    [x[:4] for x in (last, nxt, latest_season_air) if x], default=""
                )
                if not latest:
                    return "unknown"
                return "pass" if latest == year else "block"

            # 1.5 剧集证据（Sxx/Eyy/第N集）但 TMDB 搜不到：小众剧放行，勿误落电影分支
            if has_ep_evidence:
                return "unknown"

            # 2. 电影搜索（英文 → 中文）：确实查不到按 block（老电影是流量大头）；
            # 但请求失败（网络/TMDB 异常）必须放行，绝不能因查不了就删种
            search_failed = False
            for q in ([eng_title] if eng_title else []) + [c for c in cn_titles if c]:
                try:
                    candidates = _get("/search/movie", {"query": q, "language": "zh-CN"}).get("results", [])
                except Exception:
                    candidates = []
                    search_failed = True
                if candidates:
                    break
            if not candidates:
                return "unknown" if search_failed else "block"
            mid = candidates[0]["id"]
            if title_year:
                for r in candidates:
                    if (r.get("release_date") or "")[:4] == title_year:
                        mid = r["id"]
                        break
            d = _get(f"/movie/{mid}", {"language": "zh-CN"})
            ry = (d.get("release_date") or "")[:4]
            return "pass" if ry == year else "block"
        except Exception as e:
            logger.debug(f"[年份守卫] TMDB 判定异常: {e}")
            return "unknown"

    def _year_guard_check(self, torrent: dict) -> str:
        """年份守卫：非 year_guard_year 活跃内容 → 删除种子（不下载）

        Returns: "deleted" | "pass"
        """
        if not self.year_guard_year:
            return "pass"
        _key = str(getattr(self, "tmdb_api_key", "") or "").strip()
        if not _key or _key.lower().startswith(("your_", "your-", "placeholder")):
            return "pass"  # 未配/占位 TMDB key 时不判定，避免搜索失败误判为老内容
        _yg_exempt = getattr(self, "year_guard_size_exempt_bytes", 0)
        if _yg_exempt and torrent.get("size") and torrent["size"] <= _yg_exempt:
            return "pass"
        if torrent.get("progress", 0) >= 1:
            return "pass"
        if not self._is_size_guarded(torrent.get("save_path", "")):
            return "pass"
        h = torrent.get("hash")
        if not h:
            return "pass"
        if h in self._year_decisions:
            return self._year_decisions[h]
        name = torrent.get("name", "")
        cn_titles, eng_title, title_year = self._parse_guard_title(name)
        if not cn_titles and not eng_title:
            self._year_decisions[h] = "pass"
            return "pass"
        has_ep_evidence = bool(
            re.search(r"(?i)\b[Ss]\d{1,2}(?:[Ee]\d{1,4})?\b|\b[Ee]\d{1,4}\b|第\d+[集话]", name)
        )
        cache_key = (tuple(sorted(cn_titles)), eng_title, title_year)
        cached = self._year_cache.get(cache_key)
        now = time.time()
        if cached and now - cached[1] < 86400:
            verdict = cached[0]
        else:
            verdict = self._tmdb_year_verdict(
                cn_titles, eng_title, title_year, has_ep_evidence
            )
            self._year_cache[cache_key] = (verdict, now)
        if verdict == "block":
            self._year_decisions[h] = "deleted"
            name_short = name[:60]
            try:
                r = self.session.post(
                    f"{self.rpc_url}/torrents/delete",
                    data={"hashes": h, "deleteFiles": "true"},
                    timeout=30,
                )
                if r.status_code == 200:
                    logger.info(
                        f"[年份守卫] 非活跃内容（TMDB 最新更新≠{self.year_guard_year}），已删除种子: {name_short}"
                    )
                    return "deleted"
                logger.warning(f"[年份守卫] 删除失败 状态码 {r.status_code}: {name_short}")
            except Exception as e:
                logger.warning(f"[年份守卫] 删除异常 {name_short}: {e}")
            self._year_decisions[h] = "pass"
            return "pass"
        self._year_decisions[h] = "pass"
        return "pass"

    # ---- 停滞/龟速超时守卫：长时间无进展或低于阈值速度 → 删除（死种清理）----
    def _stall_guard_check(self, torrent: dict) -> str:
        """
        Returns: "deleted" | "pass"
        """
        if self.stall_guard_hours <= 0:
            return "pass"
        if torrent.get("progress", 0) >= 1:
            return "pass"
        if torrent.get("state") in ("queuedDL", "checkingDL", "checkingUP", "allocating", "checkingResumeData"):
            return "pass"
        if not self._is_size_guarded(torrent.get("save_path", "")):
            return "pass"
        h = torrent.get("hash")
        if not h:
            return "pass"
        now = time.time()
        prog = float(torrent.get("progress", 0) or 0)
        dlspeed = int(torrent.get("dlspeed", 0) or 0)
        min_bps = max(1024, int(float(getattr(self, "stall_guard_min_speed_kbps", 100.0) or 100.0) * 1024))
        time_active = float(torrent.get("time_active", 0) or 0)
        downloaded = float(torrent.get("downloaded", 0) or 0)
        avg_bps = (downloaded / time_active) if time_active > 0 else float(dlspeed)
        rec = self._stall_track.get(h)
        # 只有实时速度达到最低阈值、或进度推进超过 2% 才刷新计时，避免 22 B/s 龟速永久续命
        advanced = (
            rec is None
            or dlspeed >= min_bps
            or (prog - rec.get("progress", 0.0)) >= 0.02
        )
        if advanced:
            self._stall_track[h] = {"progress": prog, "ts": now}
        stalled_secs = now - self._stall_track[h]["ts"]
        slow_active = (time_active >= self.stall_guard_hours * 3600 and dlspeed < min_bps and avg_bps < min_bps)
        if stalled_secs >= self.stall_guard_hours * 3600 or slow_active:
            self._stall_track.pop(h, None)
            name = torrent.get("name", "unknown")
            try:
                r = self.session.post(
                    f"{self.rpc_url}/torrents/delete",
                    data={"hashes": h, "deleteFiles": "true"},
                    timeout=30,
                )
                if r.status_code == 200:
                    logger.info(
                        f"[停滞守卫] 龟速/停滞超时（速度 {dlspeed/1024:.1f}KB/s, 活跃 {time_active/3600:.1f}h, 进度 {prog:.1%}），"
                        f"已删除种子及文件: {name}"
                    )
                    return "deleted"
                logger.warning(f"[停滞守卫] 删除失败 状态码 {r.status_code}: {name}")
            except Exception as e:
                logger.warning(f"[停滞守卫] 删除异常 {name}: {e}")
        return "pass"

    def _size_guard_check(self, torrent: dict) -> str:
        """
        体积守卫：对未完成种子按 max_torrent_size_gb 裁决

        Returns:
            "deleted": 体积超限，任务及文件已删除
            "started": 暂停任务合规，已放行下载
            "pass": 不适用守卫或无需处理
        """
        size_gb = float(torrent.get("size", 0) or 0) / (1024 ** 3)
        state = torrent.get("state", "")

        if not self._is_size_guarded(torrent.get("save_path", "")):
            return "pass"

        if size_gb > self.max_torrent_size_gb:
            try:
                r = self.session.post(
                    f"{self.rpc_url}/torrents/delete",
                    data={"hashes": torrent["hash"], "deleteFiles": "true"},
                    timeout=30,
                )
                if r.status_code == 200:
                    logger.info(
                        f"[体积守卫] 超限 {size_gb:.2f}G > {self.max_torrent_size_gb:.0f}G，已删除任务及文件: "
                        f"{torrent.get('name', 'unknown')}"
                    )
                    return "deleted"
                logger.warning(f"[体积守卫] 删除失败 状态码 {r.status_code}: {torrent.get('name')}")
            except Exception as e:
                logger.warning(f"[体积守卫] 删除异常 {torrent.get('name')}: {e}")
            return "pass"

        if size_gb > 0 and state in ("pausedDL", "stoppedDL") and getattr(self, "size_guard_auto_start", False):
            if self._disk_guard_low:
                return "pass"  # 磁盘低水位期间不放行新下载
            for ep in ("start", "resume"):
                try:
                    r = self.session.post(
                        f"{self.rpc_url}/torrents/{ep}",
                        data={"hashes": torrent["hash"]},
                        timeout=30,
                    )
                    if r.status_code == 200:
                        logger.info(
                            f"[体积守卫] 合规 ({size_gb:.2f}G <= {self.max_torrent_size_gb:.0f}G)，放行下载: "
                            f"{torrent.get('name', 'unknown')}"
                        )
                        return "started"
                    if r.status_code != 404:
                        break
                except Exception as e:
                    logger.warning(f"[体积守卫] 放行异常 {torrent.get('name')}: {e}")
                    break
        return "pass"

    def _is_size_guarded(self, save_path: str) -> bool:
        if not self.size_guard_save_paths:
            return True
        prefixes = [
            p.strip().rstrip("/")
            for p in str(self.size_guard_save_paths).split(",")
            if p.strip()
        ]
        sp = (save_path or "").rstrip("/")
        return any(sp == p or sp.startswith(p + "/") for p in prefixes)

    @staticmethod
    def _parse_tags(torrent: dict) -> list:
        rt = torrent.get("tags") or []
        if isinstance(rt, str):
            return [x.strip() for x in rt.split(",") if x.strip()]
        return [str(x).strip() for x in rt if str(x).strip()]

    @staticmethod
    def _get_picker_min_seed_hours() -> float:
        try:
            from ..rss_picker import get_rss_picker
            svc = get_rss_picker()
            if svc is not None and hasattr(svc, "min_seed_hours"):
                return max(0.0, float(svc.min_seed_hours or 0.0))
        except Exception:
            pass
        try:
            import configparser
            for p in ("/app/config.ini", "/app/data/config.ini", "config.ini", "data/config.ini"):
                if Path(p).is_file():
                    cp = configparser.ConfigParser()
                    cp.read(p, encoding="utf-8")
                    if cp.has_option("rss_picker", "min_seed_hours"):
                        return max(0.0, float(cp.get("rss_picker", "min_seed_hours") or 0.0))
                    break
        except Exception:
            pass
        return 0.0

    @staticmethod
    def _update_picker_candidate_state(torrent_hash: str, verdict: str, reason: str) -> None:
        """同步更新 rss_picker.db 中对应哈希的候选状态。"""
        try:
            import sqlite3
            from contextlib import closing
            from datetime import datetime, timezone, timedelta

            rp_db = Path("/app/data/rss_picker/rss_picker.db")
            if not rp_db.is_file():
                rp_db = Path("data/rss_picker/rss_picker.db")
            if rp_db.is_file():
                tz8 = timezone(timedelta(hours=8))
                iso_now = datetime.now(tz8).isoformat()
                with closing(sqlite3.connect(str(rp_db), timeout=5)) as db:
                    db.execute(
                        "UPDATE candidates SET verdict=?, reason=?, decided_at=? WHERE LOWER(qb_hash)=?",
                        (verdict, reason, iso_now, torrent_hash.lower()),
                    )
                    try:
                        db.execute(
                            "UPDATE subscription_hits SET status=? WHERE LOWER(qb_hash)=?",
                            (verdict, torrent_hash.lower()),
                        )
                    except Exception:
                        pass
                    db.commit()
        except Exception as e:
            logger.debug(f"更新 candidates 状态失败 ({verdict}/{reason}): {e}")

    def _mark_picker_seeding(self, torrent_hash: str) -> None:
        try:
            self.session.post(
                f"{self.rpc_url}/torrents/removeTags",
                data={"hashes": torrent_hash, "tags": "picker-ready"},
                timeout=15,
            )
            self.session.post(
                f"{self.rpc_url}/torrents/addTags",
                data={"hashes": torrent_hash, "tags": "picker-seeding"},
                timeout=15,
            )
        except Exception as e:
            logger.warning(f"标记 picker-seeding 标签失败 ({torrent_hash[:8]}): {e}")
        self._update_picker_candidate_state(torrent_hash, "seeding", "uploaded_seeding")

    def _cleanup_empty_picker_torrent(self, torrent: dict) -> bool:
        """清理 rss_pool 中不含任何可上传视频文件（如 BDMV/ISO 原盘）的已完成种子。"""
        torrent_hash = torrent["hash"]
        torrent_name = torrent.get("name", "unknown")
        min_seed_h = self._get_picker_min_seed_hours()
        if min_seed_h > 0:
            base_ts = float(torrent.get("completion_on") or torrent.get("added_on") or 0)
            seed_age_h = ((time.time() - base_ts) / 3600.0) if base_ts > 0 else 0.0
            if seed_age_h < min_seed_h:
                self._mark_picker_seeding(torrent_hash)
                logger.info(
                    f"[picker] 种子无支持视频文件，保留保种后清理 ({seed_age_h:.1f}h / {min_seed_h:.1f}h): {torrent_name}"
                )
                return True
        try:
            resp = self.session.post(
                f"{self.rpc_url}/torrents/delete",
                data={"hashes": torrent_hash, "deleteFiles": "true"},
                timeout=30,
            )
            if resp.status_code == 200:
                self._update_picker_candidate_state(torrent_hash, "eliminated", "no_supported_videos")
                logger.info(f"[picker] 种子无支持视频文件（如原盘 BDMV），已自动清理释空: {torrent_name} ({torrent_hash})")
                return True
            logger.warning(f"[picker] 删除无视频文件种子失败: {torrent_hash}, 状态码: {resp.status_code}")
        except Exception as e:
            logger.warning(f"[picker] 清理无视频文件种子异常 ({torrent_hash[:8]}): {e}")
        return False

    @classmethod
    def _is_picker_managed(cls, torrent: dict) -> bool:
        tags = cls._parse_tags(torrent)
        if any(t == "picker" or t.startswith("picker-") for t in tags):
            return True
        sp = str(torrent.get("save_path") or "").rstrip("/")
        pool_paths = ["/downloads/rss_pool"]
        try:
            from ..rss_picker import get_rss_picker

            svc = get_rss_picker()
            if svc is not None and getattr(svc, "save_path", ""):
                pool_paths.append(str(svc.save_path).rstrip("/"))
        except Exception:
            pass
        return any(sp == p or sp.startswith(p + "/") for p in pool_paths if p)

    def _monitor_loop(self):
        """
        Main monitoring loop for qBittorrent.
        """
        while self.running:
            try:
                logger.debug("qBittorrent monitor loop iteration started")
                
                # 检查会话是否有效，如果无效则重新登录
                if not self.is_connected():
                    logger.info("qBittorrent session invalid, attempting to re-login")
                    if not self._login():
                        logger.warning("qBittorrent re-login failed, will retry in 10s")
                        time.sleep(10)
                        continue
                    logger.info("qBittorrent re-login successful")

                # 获取所有已完成的种子
                all_completed_torrents = self._get_completed_torrents()
                self._disk_guard_check()
                logger.debug(f"qBittorrent: Got {len(all_completed_torrents)} total torrents")

                for torrent in all_completed_torrents:
                    torrent_hash = torrent["hash"]
                    torrent_name = torrent.get("name", "unknown")
                    torrent_progress = torrent.get("progress", 0)
                    _picker_managed = self._is_picker_managed(torrent)

                    # 下载守卫（默认全关，配置开启）：只作用于未完成且非订阅池管理的种子
                    if not _picker_managed and torrent_progress < 1:
                        if self.year_guard_year > 0 and self._year_guard_check(torrent) == "deleted":
                            continue
                        if self.episode_dup_guard and self._episode_dup_check(torrent, all_completed_torrents) == "deleted":
                            continue
                        if self.stall_guard_hours > 0 and self._stall_guard_check(torrent) == "deleted":
                            continue
                        if self.max_torrent_size_gb > 0 and self._size_guard_check(torrent) != "pass":
                            continue

                    # 1. 核心改进：跳过已处理完毕的种子，极大提升大种子库处理性能
                    if torrent_hash in self._processed_torrents:
                        logger.debug(f"Skip already processed torrent: {torrent_name}")
                        continue

                    # 2. 核心改进：通过进度判断是否完成，比 filter 更稳健
                    if torrent_progress < 1:
                        logger.debug(f"Skip incomplete torrent: {torrent_name} (progress: {torrent_progress:.2%})")
                        continue

                    # RSS 订阅池门控：对比观察（picker-hold）/ 保种（picker-seeding）/
                    # 等秒传（picker-wait-<ts> 未到期）的种子暂不接管上传
                    _parsed_tags = self._parse_tags(torrent)
                    if "picker-hold" in _parsed_tags or "picker-seeding" in _parsed_tags:
                        logger.debug("picker hold/seeding: defer '%s'", torrent_name[:40])
                        continue
                    _wait_tag = next(
                        (_tg for _tg in _parsed_tags if _tg.startswith("picker-wait-")), None
                    )
                    if _wait_tag:
                        try:
                            _wts = int(_wait_tag.split("-")[-1])
                            if time.time() < _wts:
                                logger.debug(
                                    "picker gate: defer '%s' until %d", torrent_name[:40], _wts
                                )
                                continue
                        except ValueError:
                            pass

                    logger.info(f"Processing completed torrent: {torrent_name} ({torrent_hash})")

                    # 检查种子的保存路径
                    save_path = torrent.get("save_path", "")
                    if not save_path:
                        logger.error(
                            f"Failed to get save path for torrent: {torrent_hash}"
                        )
                        continue

                    # 获取种子中的文件
                    files = self._get_torrent_files(torrent_hash)
                    logger.debug(f"Torrent {torrent_name} has {len(files)} files")

                    # 记录种子是否完全处理完毕
                    torrent_fully_processed = True
                    supported_video_count = 0

                    for file in files:
                        file_name = file["name"]
                        if self._is_video_filename(file_name, self.supported_extensions):
                            supported_video_count += 1
                            # 构建完整的文件路径
                            raw_file_path = str(Path(os.path.join(save_path, file_name)))
                            
                            # 解码 URL 编码的文件名
                            decoded_path = decode_file_path(raw_file_path)
                            
                            # 应用路径映射
                            file_path = self._apply_path_mapping(decoded_path)

                            # 3. 核心改进：使用标准化路径进行“已处理”检测
                            file_path_norm = os.path.normpath(file_path).lower()
                            if any(
                                os.path.normpath(f).lower() == file_path_norm
                                for f in self._processed_files
                            ):
                                continue

                            # Path decoding and mapping already done above
                            logger.info(
                                f"qBittorrent: Detected completed video file: {file_path}"
                            )
                            # 记录种子标签供上传/洗码环节读取订阅策略
                            try:
                                self._file_tags_map[file_path] = list(_parsed_tags)
                            except Exception:
                                pass
                            # 调用回调处理文件
                            try:
                                # 回调返回 True 表示成功处理，False 表示跳过（需要重试）
                                result = self.callback(file_path, downloader_monitor=self)
                                if result is not False:  # None 或 True 都视为成功
                                    self._processed_files.add(file_path)
                                    logger.debug(
                                        f"qBittorrent: Marked file as processed: {file_path}"
                                    )
                                else:
                                    logger.info(
                                        f"qBittorrent: File not processed (will retry): {file_path}"
                                    )
                                    torrent_fully_processed = False
                            except Exception as e:
                                logger.error(
                                    f"qBittorrent: Failed to process file {file_path}: {e}"
                                )
                                torrent_fully_processed = False
                        else:
                            # 非视频文件不计入处理依赖，但有些种子可能只有非视频文件
                            pass

                    # 如果种子中所有视频文件都已处理，且该种子之前未被标记，则标记种子为已处理
                    if (
                        torrent_fully_processed
                        and torrent_hash not in self._processed_torrents
                    ):
                        # 订阅池种子无可上传视频（如 BDMV/ISO 原盘）时自动清理释空
                        if _picker_managed and supported_video_count == 0:
                            if not self._cleanup_empty_picker_torrent(torrent):
                                continue
                        self._processed_torrents.add(torrent_hash)
                        logger.info(
                            f"Marked torrent as fully processed: {torrent_hash}"
                        )

                # 等待一段时间后再次检查
                time.sleep(5)
            except Exception as e:
                logger.error(f"Error in qBittorrent monitor loop: {e}")
                time.sleep(10)  # 发生错误时，延长等待时间

    def _login(self) -> bool:
        """
        Login to qBittorrent Web UI.

        Returns:
            bool: True if login successful, False otherwise.
        """
        try:
            url = f"{self.rpc_url}/auth/login"
            data = {"username": self.username, "password": self.password}

            # 使用 session 登录，Cookie 会自动管理
            response = self.session.post(url, data=data, timeout=30)
            if response.status_code == 200 and response.text == "Ok.":
                # Session 会自动保存 Cookie
                logger.info(f"Login successful, cookies: {dict(self.session.cookies)}")
                return True
            logger.error(
                f"Login failed with status {response.status_code}: {response.text}"
            )
            return False
        except Exception as e:
            logger.error(f"Failed to login to qBittorrent: {e}")
            return False

    def _get_completed_torrents(self):
        """
        Get completed torrents from qBittorrent.

        Returns:
            list: List of completed torrents.
        """
        url = f"{self.rpc_url}/torrents/info"
        params = {"filter": "all"}  # 改用 all，手动过滤进度，避免状态误判

        max_retries = 3
        for i in range(max_retries):
            try:
                logger.debug(f"Requesting qBittorrent torrents/info (attempt {i+1}/{max_retries})")
                response = self.session.get(url, params=params, timeout=30)
                logger.debug(f"qBittorrent response status: {response.status_code}")
                if response.status_code != 200:
                    logger.warning(f"qBittorrent returned non-200 status: {response.status_code}, body: {response.text[:200]}")
                response.raise_for_status()
                result = response.json()
                logger.debug(f"qBittorrent returned {len(result)} torrents")
                return result
            except Exception as e:
                logger.warning(
                    f"获取 qBittorrent 种子列表失败 ({i+1}/{max_retries}): {e}"
                )
                if i < max_retries - 1:
                    time.sleep(2)
                else:
                    raise

    def _get_torrent_files(self, torrent_hash: str):
        """
        Get files in a torrent.

        Args:
            torrent_hash: Hash of the torrent.

        Returns:
            list: List of files in the torrent.
        """
        url = f"{self.rpc_url}/torrents/files"
        params = {"hash": torrent_hash}

        try:
            response = self.session.get(url, params=params, timeout=30)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error(f"Failed to get files for torrent {torrent_hash}: {e}")
            raise


