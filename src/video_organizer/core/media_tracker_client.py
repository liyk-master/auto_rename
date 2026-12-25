import asyncio
import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Dict, Optional

import websockets

from ..utils.logging_utils import set_file_id, clear_file_id

logger = logging.getLogger(__name__)

VIDEO_EXT = ('.mp4', '.mkv', '.avi', '.rmvb', '.mov', '.wmv', '.flv', '.ts', '.m2ts', '.webm')


class MediaTrackerClient:
    def __init__(
        self,
        config: Dict[str, Any],
        renamer=None,
        yun139_uploader=None,
        emya_controller=None,
        emya_db_config: Optional[Dict[str, Any]] = None,
    ):
        self.enabled = config.get("enabled", False)
        host = config.get("host", "localhost")
        port = int(config.get("port", 8082))
        token = config.get("token", "")
        self.ws_url = f"ws://{host}:{port}/ws?token={token}"
        self.reconnect_delay = int(config.get("reconnect_delay", 5))

        # 从 yun139_uploader 获取 app_mode（与云盘配置保持一致）
        if yun139_uploader and hasattr(yun139_uploader, 'client'):
            self.app_mode = getattr(yun139_uploader.client, 'app_mode', False)
        else:
            self.app_mode = config.get("app_mode", False)

        self.renamer = renamer
        self.yun139_uploader = yun139_uploader
        self.emya_import = config.get("emya_import", False)
        self.generate_strm = config.get("generate_strm", True)
        self.emya_controller = emya_controller
        self.emya_db_config = emya_db_config or {}

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        # 异步队列处理：避免阻塞 WebSocket 事件循环
        self._processing_queue: Optional[asyncio.Queue] = None
        self._max_concurrent = int(config.get("max_concurrent", 3))  # 最大并发处理数
        self._max_queue_size = int(config.get("max_queue_size", 10000))  # 队列最大容量

        # 统计信息
        self._total_received = 0  # 总接收数
        self._total_processed = 0  # 总处理数
        self._total_failed = 0  # 总失败数
        self._last_stats_report = 0  # 上次统计报告时间

    def start(self):
        if not self.enabled:
            logger.info("Media Tracker \u5ba2\u6237\u7aef\u672a\u542f\u7528")
            return
        if not self.renamer:
            logger.warning("Media Tracker \u7f3a\u5c11 renamer\uff0c\u65e0\u6cd5\u542f\u52a8")
            return
        if not self.yun139_uploader:
            logger.warning("Media Tracker \u7f3a\u5c11 yun139_uploader\uff0c\u65e0\u6cd5\u542f\u52a8")
            return

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="media-tracker-ws")
        self._thread.start()
        mode_label = "App \u6a21\u5f0f" if self.app_mode else "PC \u6a21\u5f0f"
        logger.info("Media Tracker \u5ba2\u6237\u7aef\u5df2\u542f\u52a8\uff08%s\uff09: %s", mode_label, self.ws_url)

    def stop(self):
        self._stop_event.set()
        logger.info("Media Tracker \u5ba2\u6237\u7aef\u5df2\u505c\u6b62")

    def _run_loop(self):
        asyncio.run(self._ws_loop())

    async def _ws_loop(self):
        """WebSocket \u4e3b\u5faa\u73af + \u542f\u52a8\u5e76\u53d1\u5904\u7406\u961f\u5217"""
        # \u521b\u5efa\u5904\u7406\u961f\u5217\uff08\u5e26\u5bb9\u91cf\u9650\u5236\uff09
        self._processing_queue = asyncio.Queue(maxsize=self._max_queue_size)

        # \u542f\u52a8\u5e76\u53d1\u5de5\u4f5c\u534f\u7a0b
        workers = [
            asyncio.create_task(self._worker(i))
            for i in range(self._max_concurrent)
        ]

        # \u542f\u52a8\u7edf\u8ba1\u62a5\u544a\u4efb\u52a1
        stats_task = asyncio.create_task(self._stats_reporter())

        # WebSocket \u8fde\u63a5\u5faa\u73af
        ws_task = asyncio.create_task(self._ws_receive_loop())

        try:
            await ws_task
        finally:
            # \u6e05\u7406\uff1a\u901a\u77e5\u6240\u6709 worker \u505c\u6b62
            for _ in range(self._max_concurrent):
                await self._processing_queue.put(None)
            await asyncio.gather(*workers, return_exceptions=True)
            stats_task.cancel()

    async def _ws_receive_loop(self):
        """WebSocket \u63a5\u6536\u5faa\u73af"""
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(self.ws_url) as ws:
                    logger.info("\u5df2\u8fde\u63a5\u5230 Media Tracker WebSocket")
                    async for message in ws:
                        if self._stop_event.is_set():
                            break
                        try:
                            data = json.loads(message)
                            await self._handle_message(data)
                        except json.JSONDecodeError:
                            logger.warning("WS \u6d88\u606f\u89e3\u6790\u5931\u8d25: %s", message[:200])
                        except Exception as e:
                            logger.error("WS \u6d88\u606f\u5904\u7406\u5931\u8d25: %s", e, exc_info=True)
            except (websockets.ConnectionClosed, ConnectionError, OSError) as e:
                if not self._stop_event.is_set():
                    logger.warning(
                        "WS \u8fde\u63a5\u65ad\u5f00 (%s), %ss \u540e\u91cd\u8fde...",
                        e, self.reconnect_delay,
                    )
                    await asyncio.sleep(self.reconnect_delay)
            except Exception as e:
                logger.error("WS \u8fde\u63a5\u5f02\u5e38: %s", e, exc_info=True)
                await asyncio.sleep(self.reconnect_delay)

    async def _stats_reporter(self):
        """定期报告处理统计（仅在有变化时打印）"""
        last_received = 0
        last_processed = 0
        last_failed = 0
        while True:
            try:
                await asyncio.sleep(30)
                if (self._total_received != last_received or
                        self._total_processed != last_processed or
                        self._total_failed != last_failed):
                    queue_size = self._processing_queue.qsize() if self._processing_queue else 0
                    logger.info(
                        "Media Tracker 统计 - 接收: %d, 已处理: %d, 失败: %d, 队列积压: %d",
                        self._total_received, self._total_processed, self._total_failed, queue_size
                    )
                    last_received = self._total_received
                    last_processed = self._total_processed
                    last_failed = self._total_failed
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("统计报告失败: %s", e)

    async def _worker(self, worker_id: int):
        """\u5e76\u53d1\u5904\u7406 worker\uff0c\u907f\u514d\u963b\u585e WebSocket \u4e8b\u4ef6\u5faa\u73af"""
        logger.info(f"Media Tracker worker-{worker_id} \u5df2\u542f\u52a8")
        while True:
            task = await self._processing_queue.get()
            if task is None:  # \u505c\u6b62\u4fe1\u53f7
                logger.info(f"Media Tracker worker-{worker_id} \u6536\u5230\u505c\u6b62\u4fe1\u53f7")
                break
            try:
                # \u5728\u7ebf\u7a0b\u6c60\u4e2d\u6267\u884c\u540c\u6b65\u5904\u7406\u903b\u8f91\uff08\u907f\u514d\u963b\u585e asyncio\uff09
                loop = asyncio.get_event_loop()
                if isinstance(task, tuple):
                    task_type, payload = task
                    if task_type == "delete":
                        await loop.run_in_executor(None, self._handle_media_deleted_sync, payload)
                    elif task_type == "update":
                        await loop.run_in_executor(None, self._handle_media_updated_sync, payload)
                else:
                    await loop.run_in_executor(None, self._handle_new_media_sync, task)
                self._total_processed += 1
            except Exception as e:
                logger.error(f"Worker-{worker_id} \u5904\u7406\u6d88\u606f\u5931\u8d25: %s", e, exc_info=True)
                self._total_failed += 1
            finally:
                self._processing_queue.task_done()
        logger.info(f"Media Tracker worker-{worker_id} \u5df2\u9000\u51fa")

    async def _handle_message(self, data: Dict):
        msg_type = data.get("type")
        payload = data.get("payload", data)
        if msg_type == "new_media":
            self._total_received += 1
            queue_size = self._processing_queue.qsize()

            # \u961f\u5217\u5bb9\u91cf\u68c0\u67e5
            if queue_size >= self._max_queue_size * 0.9:
                logger.warning(
                    f"\u961f\u5217\u63a5\u8fd1\u6ee1\u8f7d ({queue_size}/{self._max_queue_size}), "
                    f"\u5efa\u8bae\u589e\u52a0 max_concurrent \u6216 max_queue_size"
                )

            # \u5c1d\u8bd5\u653e\u5165\u961f\u5217\uff0c\u5982\u679c\u6ee1\u4e86\u5219\u963b\u585e\u7b49\u5f85
            try:
                await asyncio.wait_for(
                    self._processing_queue.put(payload),
                    timeout=10.0  # \u6700\u591a\u7b49\u5f8510\u79d2
                )
            except asyncio.TimeoutError:
                logger.error(
                    f"\u961f\u5217\u5df2\u6ee1\u4e14\u7b49\u5f85\u8d85\u65f6\uff0c\u4e22\u5f03\u6d88\u606f: {payload.get('file_name', '')[:50]}"
                )
                self._total_failed += 1
        elif msg_type == "media_updated":
            self._total_received += 1
            try:
                await asyncio.wait_for(
                    self._processing_queue.put(("update", payload)),
                    timeout=10.0
                )
            except asyncio.TimeoutError:
                logger.error(
                    f"\u961f\u5217\u5df2\u6ee1\u4e14\u7b49\u5f85\u8d85\u65f6\uff0c\u4e22\u5f03 media_updated: {payload.get('file_name', '')[:50]}"
                )
                self._total_failed += 1
        elif msg_type == "media_deleted":
            self._total_received += 1
            try:
                await asyncio.wait_for(
                    self._processing_queue.put(("delete", payload)),
                    timeout=10.0
                )
            except asyncio.TimeoutError:
                logger.error(
                    f"\u961f\u5217\u5df2\u6ee1\u4e14\u7b49\u5f85\u8d85\u65f6\uff0c\u4e22\u5f03 media_deleted: {payload.get('file_name', '')[:50]}"
                )

    def _handle_new_media_sync(self, payload: Dict):
        file_name = payload.get("file_name", "")
        set_file_id(file_name)
        sha256 = payload.get("sha256", "")
        file_size = payload.get("file_size", 0)
        tmdb_id = payload.get("tmdb_id")
        media_type = payload.get("media_type")
        title = payload.get("title", file_name)
        strm_url = ""
        metadata = None
        renamed_filename = ""
        season = None
        episode = None
        quality_tags = None

        if not file_name or not sha256 or not file_size:
            logger.warning("new_media \u6570\u636e\u4e0d\u5b8c\u6574: %s", payload)
            clear_file_id()
            return

        logger.info("\u5904\u7406 new_media: %s (%s bytes)", file_name, file_size)

        try:
            # ── 如果外部提供了 suggested_path，跳过 TMDB 处理 ──
            suggested_path = payload.get("suggested_path", "")
            if suggested_path:
                suggested_path = suggested_path.replace("/", "\\")
                parts = [p for p in suggested_path.split("\\") if p]
                if len(parts) < 1:
                    logger.warning("suggested_path 格式无效: %s", suggested_path)
                    return
                renamed_filename = parts[-1]
                folder_parts = [p for p in parts[:-1] if p and p.lower() != "media"]

                season_episode_match = re.search(r'S(\d+)E(\d+)', title, re.IGNORECASE)
                if not season_episode_match:
                    season_episode_match = re.search(r'S(\d+)E(\d+)', renamed_filename, re.IGNORECASE)
                if season_episode_match:
                    season = int(season_episode_match.group(1))
                    episode = int(season_episode_match.group(2))
                    logger.info("suggested_path 分支提取季集: S%02dE%02d", season, episode)

                if self.renamer:
                    quality_tags = self.renamer._extract_keywords(Path(renamed_filename).stem)

                logger.info("使用 suggested_path 跳过 TMDB: %s", suggested_path)
            else:
                # 原有的 TMDB 处理逻辑
                # 优化路径：如果有 tmdb_id，跳过 TMDB 搜索步骤
                if tmdb_id and media_type:
                    logger.info("使用外部 tmdb_id=%s 跳过 TMDB 搜索步骤", tmdb_id)

                    # 1. 从 title/file_name 中提取季集信息（简单正则）
                    season = None
                    episode = None
                    season_episode_match = re.search(r'S(\d+)E(\d+)', title, re.IGNORECASE)
                    if not season_episode_match:
                        season_episode_match = re.search(r'S(\d+)E(\d+)', file_name, re.IGNORECASE)
                    if season_episode_match:
                        season = int(season_episode_match.group(1))
                        episode = int(season_episode_match.group(2))
                        logger.info("提取季集: S%02dE%02d", season, episode)

                    # 2. 从文件名提取品质标签（quality_tags）
                    name_stem = Path(file_name).stem
                    quality_tags = self.renamer._extract_keywords(name_stem)

                    # 3. 构造基础 metadata，包含外部提供的 tmdb_id 和品质标签
                    metadata = {
                        "tmdb_id": tmdb_id,
                        "media_type": media_type,
                        "season": season,
                        "episode": episode,
                        "quality_tags": quality_tags,
                        "original_filename": file_name,
                    }

                    # 3. 直接用 tmdb_id 调用 TMDB API 获取详细信息
                    #    _enrich_with_tmdb 内部已支持：当 metadata["tmdb_id"] 存在时，
                    #    跳过搜索，直接调用 get_tv_details() 或 get_movie_details()
                    metadata = self.renamer._enrich_with_tmdb(metadata)

                    if not metadata or not metadata.get("tmdb_id"):
                        # TMDB 查询失败（tmdb_id 无效或网络错误），回退到完整流程
                        logger.warning("使用 tmdb_id 查询失败，回退到文件名解析")
                        metadata = self.renamer.extract_metadata(
                            file_name, media_type_hint=media_type
                        )
                else:
                    # 原有流程：完整的文件名解析 + TMDB 搜索
                    logger.info("未提供 tmdb_id，使用标准流程")
                    metadata = self.renamer.extract_metadata(
                        file_name, media_type_hint=media_type
                    )

                if not metadata:
                    logger.warning("无法提取元数据: %s", file_name)
                    return

                # 生成标准化的路径结构（仅用于文件夹结构）
                new_path = self.renamer.generate_new_path(metadata, original_path=file_name)
                folder_parts = list(new_path.parent.parts)

                # 优先使用 WS 数据中已重命名的 title（保留完整信息），否则用重构的文件名
                renamed_filename = Path(title).name if title and title != file_name else new_path.name
                logger.info("路径整理: %s -> %s", file_name, new_path)

            uploader = self.yun139_uploader

            # === App \u6a21\u5f0f\uff1a\u79d2\u4f20 + \u91cd\u547d\u540d + \u751f\u6210 STRM\uff08\u4f7f\u7528 fileId\uff09 ===
            if self.app_mode:
                logger.info("App \u6a21\u5f0f\uff1a\u521b\u5efa\u4e91\u76d8\u76ee\u5f55 \u2192 \u79d2\u4f20 \u2192 \u91cd\u547d\u540d \u2192 \u751f\u6210 STRM")

                # \u5728139\u4e91\u76d8\u521b\u5efa\u5bf9\u5e94\u7684\u6587\u4ef6\u5939\u7ed3\u6784
                parent_id = uploader.parent_id
                for folder_name in folder_parts:
                    safe_name = re.sub(r'[\\/:*?"<>|]', "", folder_name)
                    fid = uploader._get_or_create_folder(safe_name, parent_id)
                    if fid:
                        parent_id = fid
                    else:
                        logger.error(
                            "\u521b\u5efa\u6587\u4ef6\u5939\u5931\u8d25: %s (\u7236: %s)", safe_name, parent_id,
                        )
                        return

                # \u4f7f\u7528\u91cd\u547d\u540d\u540e\u7684\u6587\u4ef6\u540d\u8fdb\u884c\u79d2\u4f20
                upload_name = renamed_filename
                if upload_name.lower().endswith(VIDEO_EXT):
                    upload_name += ".jpg"

                client = uploader.client
                result = client.rapid_upload(
                    sha256=sha256,
                    size=file_size,
                    filename=upload_name,
                    parent_id=parent_id,
                    app_mode=self.app_mode,
                )

                if result.get("success"):
                    logger.info("\u79d2\u4f20\u6210\u529f: %s -> %s/%s", file_name, "/".join(folder_parts), upload_name)

                    # \u5982\u679c\u4f7f\u7528\u4e86 app_mode \u4f2a\u88c5\uff0c\u9700\u8981\u5c06\u6587\u4ef6\u91cd\u547d\u540d\u56de\u539f\u59cb\u540d\u79f0
                    if upload_name != renamed_filename:
                        file_id = result.get("fileId")
                        if file_id:
                            try:
                                # \u6784\u9020 FileInfo \u5bf9\u8c61\u7528\u4e8e\u91cd\u547d\u540d
                                from ..upload.yun139_client import FileInfo
                                from datetime import datetime

                                file_info = FileInfo(
                                    id=file_id,
                                    name=upload_name,  # \u5f53\u524d\u4e91\u76d8\u4e2d\u7684\u540d\u79f0\uff08\u5e26 .jpg\uff09
                                    size=file_size,
                                    is_folder=False,
                                    created_time=datetime.now(),
                                    modified_time=datetime.now(),
                                )

                                # \u91cd\u547d\u540d\u4e3a\u539f\u59cb\u6587\u4ef6\u540d\uff08\u4e0d\u5e26 .jpg\uff09
                                if client.rename(file_info, renamed_filename):
                                    logger.info("\u91cd\u547d\u540d\u6210\u529f: %s -> %s", upload_name, renamed_filename)
                                else:
                                    logger.warning("\u91cd\u547d\u540d\u5931\u8d25: %s -> %s", upload_name, renamed_filename)
                            except Exception as e:
                                logger.error("\u91cd\u547d\u540d\u65f6\u51fa\u9519: %s", e, exc_info=True)
                        else:
                            logger.warning("\u79d2\u4f20\u7ed3\u679c\u4e2d\u672a\u8fd4\u56de fileId\uff0c\u65e0\u6cd5\u91cd\u547d\u540d")
                    else:
                        file_id = result.get("fileId")

                    # \u751f\u6210 STRM \u6587\u4ef6\uff08App \u6a21\u5f0f\u4f7f\u7528 fileId\uff09
                    if self.generate_strm and file_id and uploader.strm_server and uploader.strm_output_dir:
                        try:
                            logger.info("\u751f\u6210 STRM \u6587\u4ef6\uff08App \u6a21\u5f0f\uff0cfileId\uff09: %s", renamed_filename)
                            strm_url = uploader.generate_strm_url(
                                file_id=file_id,
                                file_name=renamed_filename,
                            )
                            if strm_url:
                                strm_path = uploader.generate_strm_file(
                                    strm_url=strm_url,
                                    file_name=renamed_filename,
                                    folder_structure=folder_parts
                                )
                                if strm_path:
                                    logger.info("STRM \u6587\u4ef6\u5df2\u751f\u6210: %s", strm_path)
                                else:
                                    logger.warning("\u751f\u6210 STRM \u6587\u4ef6\u5931\u8d25")
                            else:
                                logger.warning("\u751f\u6210 STRM URL \u5931\u8d25")
                        except Exception as e:
                            logger.error("\u751f\u6210 STRM \u6587\u4ef6\u65f6\u51fa\u9519: %s", e, exc_info=True)
                else:
                    logger.warning("\u79d2\u4f20\u5931\u8d25: %s, result=%s", file_name, result)

            # === PC \u6a21\u5f0f\uff1a\u76f4\u63a5\u751f\u6210 STRM\uff08\u4f7f\u7528 SHA256\uff0c\u65e0\u9700\u79d2\u4f20\u548c\u521b\u5efa\u4e91\u76d8\u76ee\u5f55\uff09 ===
            else:
                logger.info("PC \u6a21\u5f0f\uff1a\u76f4\u63a5\u751f\u6210 STRM\uff08\u4e0d\u521b\u5efa\u4e91\u76d8\u76ee\u5f55\uff09")

                if self.generate_strm and uploader.strm_server and uploader.strm_output_dir:
                    try:
                        logger.info("\u751f\u6210 STRM \u6587\u4ef6\uff08PC \u6a21\u5f0f\uff0cSHA256\uff09: %s", renamed_filename)

                        # \u6784\u9020\u9ed8\u8ba4\u5206\u7247\u4fe1\u606f
                        part_infos = [
                            {
                                "partNumber": 1,
                                "partSize": min(
                                    uploader.client._get_part_size(file_size), file_size
                                ),
                                "parallelHashCtx": {"partOffset": 0},
                            }
                        ]

                        strm_url = uploader.generate_strm_url(
                            file_id="",  # PC \u6a21\u5f0f\u4e0d\u4f7f\u7528 fileId
                            file_name=renamed_filename,
                            content_hash=sha256,
                            file_size=file_size,
                            part_infos=part_infos,
                        )

                        if strm_url:
                            strm_path = uploader.generate_strm_file(
                                strm_url=strm_url,
                                file_name=renamed_filename,
                                folder_structure=folder_parts
                            )
                            if strm_path:
                                logger.info("STRM \u6587\u4ef6\u5df2\u751f\u6210: %s", strm_path)
                            else:
                                logger.warning("\u751f\u6210 STRM \u6587\u4ef6\u5931\u8d25")
                        else:
                            logger.warning("\u751f\u6210 STRM URL \u5931\u8d25")
                    except Exception as e:
                        logger.error("\u751f\u6210 STRM \u6587\u4ef6\u65f6\u51fa\u9519: %s", e, exc_info=True)
                else:
                    logger.info("\u672a\u914d\u7f6e STRM \u670d\u52a1\u5668\uff0c\u8df3\u8fc7 STRM \u751f\u6210")

            # === emya 入库（如果启用，独立于 STRM） ===
            if self.emya_import and self.emya_controller:
                try:
                    emya_media_url = ""
                    if uploader.strm_server and sha256 and file_size:
                        emya_media_url = uploader.generate_strm_url(
                            file_id="",
                            file_name=renamed_filename,
                            content_hash=sha256,
                            file_size=file_size,
                            part_infos=[
                                {
                                    "partNumber": 1,
                                    "partSize": min(
                                        uploader.client._get_part_size(file_size), file_size
                                    ),
                                    "parallelHashCtx": {"partOffset": 0},
                                }
                            ],
                        )
                    elif strm_url:
                        emya_media_url = strm_url

                    if emya_media_url:
                        tmdb_client = getattr(self.renamer, 'tmdb_client', None) if self.renamer else None
                        emya_result = self.emya_controller.import_by_path(
                            folder_parts=folder_parts,
                            media_url=emya_media_url,
                            quality_tags=quality_tags,
                            file_size=file_size,
                            season=season,
                            episode=episode,
                            tmdb_client=tmdb_client,
                            content_hash=sha256,
                        )
                        if emya_result.success:
                            logger.info("emya 入库成功: video_id=%s, title=%s", emya_result.data.get("video_id"), emya_result.data.get("title"))
                        else:
                            logger.warning("emya 入库失败: %s", emya_result.message)
                    else:
                        logger.warning("emya 入库: 无法构建 media_url，跳过")
                except Exception as e:
                    logger.error("emya 入库异常: %s", e, exc_info=True)

        except Exception as e:
            logger.error("\u5904\u7406 new_media \u5931\u8d25 (%s): %s", file_name, e, exc_info=True)
        finally:
            clear_file_id()

    def _handle_media_deleted_sync(self, payload: Dict):
        sha256 = payload.get("sha256", "")
        set_file_id(payload.get("file_name") or sha256 or "deleted")
        if not sha256:
            logger.warning("media_deleted \u6570\u636e\u7f3a\u5c11 sha256: %s", payload)
            clear_file_id()
            return
        logger.info("\u5904\u7406 media_deleted: sha256=%s...", sha256[:16])
        if self.emya_import and self.emya_controller:
            result = self.emya_controller.delete_media_by_sha256(
                sha256,
                file_name=payload.get("file_name"),
                file_size=payload.get("file_size"),
            )
            if result.success:
                logger.info("emya \u5220\u9664\u6210\u529f: %s", result.message)
            else:
                logger.warning("emya \u5220\u9664\u5931\u8d25: %s", result.message)
        else:
            logger.info("emya \u672a\u542f\u7528\uff08emya_import=False\uff09\uff0c\u8df3\u8fc7\u5220\u9664")
        clear_file_id()

    def _handle_media_updated_sync(self, payload: Dict):
        sha256 = payload.get("sha256", "")
        file_name = payload.get("file_name", "")
        set_file_id(file_name)
        file_size = payload.get("file_size", 0)
        tmdb_id = payload.get("tmdb_id")
        suggested_path = payload.get("suggested_path", "")

        if not sha256 or not suggested_path or not tmdb_id:
            logger.warning("media_updated \u6570\u636e\u4e0d\u5b8c\u6574: %s", payload)
            clear_file_id()
            return

        logger.info("\u5904\u7406 media_updated: %s (tmdb_id=%s)", file_name, tmdb_id)

        # Step 1: \u89e3\u6790 folder_parts
        suggested_path = suggested_path.replace("/", "\\")
        parts = [p for p in suggested_path.split("\\") if p]
        if len(parts) < 1:
            logger.warning("media_updated suggested_path \u65e0\u6548: %s", suggested_path)
            clear_file_id()
            return
        renamed_filename = parts[-1]
        folder_parts = [p for p in parts[:-1] if p and p.lower() != "media"]

        # \u63d0\u53d6\u5b63\u96c6
        season = None
        episode = None
        title = payload.get("title", renamed_filename)
        season_episode_match = re.search(r'S(\d+)E(\d+)', title, re.IGNORECASE)
        if not season_episode_match:
            season_episode_match = re.search(r'S(\d+)E(\d+)', renamed_filename, re.IGNORECASE)
        if season_episode_match:
            season = int(season_episode_match.group(1))
            episode = int(season_episode_match.group(2))

        quality_tags = self.renamer._extract_keywords(Path(renamed_filename).stem) if self.renamer else None

        # Step 2: \u5220\u9664\u65e7 media\uff08\u786c\u5220\u9664\u94fe\uff09
        if self.emya_import and self.emya_controller:
            delete_result = self.emya_controller.delete_media_by_sha256(
                sha256,
                file_name=file_name,
                file_size=file_size or None,
            )
            if delete_result.success:
                logger.info("emya \u65e7\u8bb0\u5f55\u5220\u9664\u6210\u529f: %s", delete_result.message)
            else:
                logger.warning("emya \u65e7\u8bb0\u5f55\u5220\u9664\u5931\u8d25\uff08\u53ef\u80fd\u4e0d\u5b58\u5728\uff09: %s", delete_result.message)

        # Step 3: \u6784\u5efa media_url \u5e76\u91cd\u65b0\u5165\u5e93
        if self.emya_import and self.emya_controller:
            uploader = self.yun139_uploader
            emya_media_url = ""
            if uploader and uploader.strm_server and sha256 and file_size:
                emya_media_url = uploader.generate_strm_url(
                    file_id="",
                    file_name=renamed_filename,
                    content_hash=sha256,
                    file_size=file_size,
                    part_infos=[
                        {
                            "partNumber": 1,
                            "partSize": min(
                                uploader.client._get_part_size(file_size), file_size
                            ),
                            "parallelHashCtx": {"partOffset": 0},
                        }
                    ],
                )

            if not emya_media_url:
                logger.warning("media_updated: \u65e0\u6cd5\u6784\u5efa media_url\uff0c\u8df3\u8fc7\u91cd\u65b0\u5165\u5e93")
                clear_file_id()
                return

            tmdb_client = getattr(self.renamer, 'tmdb_client', None) if self.renamer else None
            emya_result = self.emya_controller.import_by_path(
                folder_parts=folder_parts,
                media_url=emya_media_url,
                quality_tags=quality_tags,
                file_size=file_size,
                season=season,
                episode=episode,
                tmdb_client=tmdb_client,
                content_hash=sha256,
            )
            if emya_result.success:
                logger.info("emya \u91cd\u65b0\u5165\u5e93\u6210\u529f: video_id=%s, title=%s",
                            emya_result.data.get("video_id"), emya_result.data.get("title"))
            else:
                logger.warning("emya \u91cd\u65b0\u5165\u5e93\u5931\u8d25: %s", emya_result.message)
        clear_file_id()
