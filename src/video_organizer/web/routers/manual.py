"""
手动处理路由

提供手动触发文件处理的 API。
"""

import asyncio
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import require_admin
from ..services.state import get_state_manager
from ...utils.logging_utils import set_file_id, clear_file_id

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_admin)])

DEFAULT_VALIDATE_CONCURRENCY = 10

# 信号量与专用线程池：按配置懒创建，随 validate_concurrency 变化重建
_validate_semaphore: Optional[asyncio.Semaphore] = None
_validate_semaphore_concurrency: Optional[int] = None
_validate_executor: Optional[ThreadPoolExecutor] = None
_validate_executor_concurrency: Optional[int] = None
_executor_lock = threading.Lock()


def _get_validate_concurrency() -> int:
    """读取配置中的识别接口并发数"""
    try:
        config = get_state_manager().get_config()
        return int(
            config.get("tmdb", {}).get(
                "validate_concurrency", DEFAULT_VALIDATE_CONCURRENCY
            )
        )
    except Exception:
        return DEFAULT_VALIDATE_CONCURRENCY


def _get_validate_semaphore() -> asyncio.Semaphore:
    """获取识别接口信号量（按配置创建）"""
    global _validate_semaphore, _validate_semaphore_concurrency
    concurrency = _get_validate_concurrency()
    if _validate_semaphore is None or _validate_semaphore_concurrency != concurrency:
        _validate_semaphore = asyncio.Semaphore(concurrency)
        _validate_semaphore_concurrency = concurrency
        logger.info(f"识别接口并发信号量已创建: {concurrency}")
    return _validate_semaphore


def _get_validate_executor() -> ThreadPoolExecutor:
    """获取识别接口专用线程池（避免阻塞 FastAPI 全局默认池）"""
    global _validate_executor, _validate_executor_concurrency
    concurrency = _get_validate_concurrency()
    with _executor_lock:
        if _validate_executor is None or _validate_executor_concurrency != concurrency:
            if _validate_executor is not None:
                _validate_executor.shutdown(wait=False)
            _validate_executor = ThreadPoolExecutor(
                max_workers=concurrency,
                thread_name_prefix="manual_validate",
            )
            _validate_executor_concurrency = concurrency
            logger.info(f"识别接口专用线程池已创建: {concurrency} workers")
        return _validate_executor


class ProcessFileRequest(BaseModel):
    """处理文件请求"""

    file_path: str
    force: bool = False  # 是否强制处理（即使已在队列中）


class ProcessFileResponse(BaseModel):
    """处理文件响应"""

    success: bool
    message: str
    file_path: str


class ScanDirectoryRequest(BaseModel):
    """扫描目录请求"""

    directory: str
    recursive: bool = True
    extensions: Optional[List[str]] = None


class ScanDirectoryResponse(BaseModel):
    """扫描目录响应"""

    success: bool
    directory: str
    files: List[str]
    count: int


class PreviewRequest(BaseModel):
    """预览请求"""

    file_path: str


class PreviewResponse(BaseModel):
    """预览响应"""

    success: bool
    file_path: str
    original_name: str
    suggested_name: Optional[str] = None
    media_type: Optional[str] = None
    metadata: Optional[dict] = None
    error: Optional[str] = None


class ValidateRequest(BaseModel):
    """刮削验证请求"""

    file_path: str
    media_type: Optional[str] = None


class ValidateResponse(BaseModel):
    """刮削验证响应"""

    success: bool
    file_path: str
    original_name: str
    title: Optional[str] = None
    year: Optional[int] = None
    season: Optional[int] = None
    episode: Optional[int] = None
    episode_title: Optional[str] = None
    media_type: Optional[str] = None
    tmdb_matched: bool = False
    tmdb_info: Optional[dict] = None
    suggested_name: Optional[str] = None
    suggested_path: Optional[str] = None
    confidence: Optional[float] = None
    quality_tags: Optional[str] = None
    release_group: Optional[str] = None
    episode_title: Optional[str] = None
    error: Optional[str] = None


# 手动处理只允许这些媒体/字幕扩展名，避免把 config.ini、数据库、源码
# 等应用文件当成视频上传到网盘。
_MEDIA_SUFFIXES = {
    ".mp4",
    ".mkv",
    ".avi",
    ".mov",
    ".wmv",
    ".flv",
    ".f4v",
    ".webm",
    ".mpg",
    ".mpeg",
    ".m2v",
    ".m4v",
    ".ts",
    ".m2ts",
    ".mts",
    ".rm",
    ".rmvb",
    ".asf",
    ".vob",
    ".3gp",
    ".ogv",
    ".iso",
    ".strm",
    ".srt",
    ".ass",
    ".ssa",
    ".sub",
    ".idx",
    ".sup",
}


def _allowed_media_suffixes(config: dict) -> set:
    suffixes = set(_MEDIA_SUFFIXES)
    raw = str(config.get("monitoring", {}).get("supported_extensions", ""))
    suffixes.update(
        item.strip().lower() for item in raw.split(",") if item.strip().startswith(".")
    )
    return suffixes


def _is_media_file(path: Path, config: dict) -> bool:
    return path.suffix.lower() in _allowed_media_suffixes(config)


@router.post("/process", response_model=ProcessFileResponse)
async def process_file(request: ProcessFileRequest):
    """
    手动处理单个文件

    触发指定文件的重命名和上传流程。

    Args:
        request: 包含 file_path 和 force 的请求
    """
    try:
        state = get_state_manager()
        handler = state.get_video_handler()

        if handler is None:
            raise HTTPException(status_code=503, detail="系统未就绪")

        config = state.get_config() or {}
        file_path = Path(request.file_path)

        if not file_path.exists():
            raise HTTPException(
                status_code=404, detail=f"文件不存在: {request.file_path}"
            )

        if not file_path.is_file():
            raise HTTPException(
                status_code=400, detail=f"不是有效文件: {request.file_path}"
            )

        if not _is_media_file(file_path, config):
            raise HTTPException(
                status_code=400,
                detail=f"不支持的文件类型，拒绝处理: {request.file_path}",
            )

        # 检查是否已在队列中
        if not request.force:
            queued_files = state.get_queued_files()
            processing_files = state.get_processing_files()

            if str(file_path) in queued_files or str(file_path) in processing_files:
                return ProcessFileResponse(
                    success=False,
                    message="文件已在处理队列中，如需重新处理请使用 force=true",
                    file_path=request.file_path,
                )

        # 触发处理
        handler.force_process_file(str(file_path))

        logger.info(f"已手动触发文件处理: {request.file_path}")

        return ProcessFileResponse(
            success=True,
            message=f"已添加到处理队列: {request.file_path}",
            file_path=request.file_path,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"处理文件失败: {e}")
        raise HTTPException(status_code=500, detail=f"处理文件失败: {e}")


@router.post("/scan", response_model=ScanDirectoryResponse)
async def scan_directory(request: ScanDirectoryRequest):
    """
    扫描目录查找视频文件

    返回目录中的所有视频文件列表。

    Args:
        request: 包含 directory, recursive, extensions 的请求
    """
    try:
        directory = Path(request.directory)

        if not directory.exists():
            raise HTTPException(
                status_code=404, detail=f"目录不存在: {request.directory}"
            )

        if not directory.is_dir():
            raise HTTPException(
                status_code=400, detail=f"不是有效目录: {request.directory}"
            )

        # 获取支持的视频扩展名
        state = get_state_manager()
        config = state.get_config()

        if request.extensions:
            extensions = [
                ext.lower() if ext.startswith(".") else f".{ext.lower()}"
                for ext in request.extensions
            ]
        else:
            extensions = config.get("monitoring", {}).get(
                "supported_extensions", [".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv"]
            )

        # 扫描文件
        video_files = []

        if request.recursive:
            for ext in extensions:
                video_files.extend(directory.rglob(f"*{ext}"))
        else:
            for ext in extensions:
                video_files.extend(directory.glob(f"*{ext}"))

        # 转换为字符串列表（使用 as_posix() 确保 Linux 下正斜杠）
        file_list = [f.as_posix() for f in video_files if f.is_file()]

        return ScanDirectoryResponse(
            success=True,
            directory=str(Path(request.directory).as_posix()),
            files=file_list,
            count=len(file_list),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"扫描目录失败: {e}")
        raise HTTPException(status_code=500, detail=f"扫描目录失败: {e}")


@router.post("/process-batch")
async def process_batch_files(file_paths: List[str]):
    """
    批量处理文件

    将多个文件添加到处理队列。

    Args:
        file_paths: 文件路径列表
    """
    try:
        state = get_state_manager()
        handler = state.get_video_handler()

        if handler is None:
            raise HTTPException(status_code=503, detail="系统未就绪")

        config = state.get_config() or {}
        added_count = 0
        skipped_count = 0
        errors = []

        queued_files = state.get_queued_files()
        processing_files = state.get_processing_files()

        for file_path in file_paths:
            path = Path(file_path)

            if not path.exists() or not path.is_file():
                errors.append(f"{file_path}: 文件不存在或不是文件")
                continue

            if not _is_media_file(path, config):
                errors.append(f"{file_path}: 不支持的文件类型")
                continue

            if str(path) in queued_files or str(path) in processing_files:
                skipped_count += 1
                continue

            handler.force_process_file(str(path))
            added_count += 1

        logger.info(f"批量处理: 添加 {added_count} 个文件，跳过 {skipped_count} 个")

        return {
            "success": True,
            "message": f"已添加 {added_count} 个文件到队列",
            "added_count": added_count,
            "skipped_count": skipped_count,
            "errors": errors if errors else None,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"批量处理失败: {e}")
        raise HTTPException(status_code=500, detail=f"批量处理失败: {e}")


def _do_preview(raw_path: str, config: dict) -> PreviewResponse:
    file_path = Path(raw_path)

    if not file_path.exists():
        raise HTTPException(status_code=404, detail=f"文件不存在: {raw_path}")

    original_name = file_path.stem if file_path.suffix else file_path.name
    tmdb_config = config.get("tmdb", {})

    from ...core.renamer import VideoRenamer

    tmdb_client = get_state_manager().get_tmdb_client()

    set_file_id(raw_path)
    try:
        renamer = VideoRenamer(
            tmdb_api_key=tmdb_config.get("api_key", ""),
            naming_rules=config.get("naming_rules", config.get("naming", {})),
            config=config,
        )
        if tmdb_client:
            renamer.tmdb_client = tmdb_client

        metadata = renamer.extract_metadata(raw_path)
    finally:
        clear_file_id()

    title = metadata.get("show_name") or metadata.get("title") or None
    raw_year = metadata.get("year")
    year = int(raw_year) if raw_year and str(raw_year).strip().isdigit() else None
    season = int(metadata["season"]) if metadata.get("season") else None
    episode = int(metadata["episode"]) if metadata.get("episode") else None
    episode_title = metadata.get("episode_title") or None
    media_type = metadata.get("media_type")

    tmdb_matched = bool(metadata.get("tmdb_id"))
    suggested_name = None

    try:
        new_path = renamer.generate_new_path(metadata, original_path=file_path)
        if new_path:
            suggested_name = str(new_path.name)
    except Exception:
        pass

    return PreviewResponse(
        success=True,
        file_path=raw_path,
        original_name=original_name,
        suggested_name=suggested_name,
        media_type=media_type,
        metadata={
            "title": title,
            "season": season,
            "episode": episode,
            "year": year,
            "episode_title": episode_title,
            "tmdb_matched": tmdb_matched,
        },
    )


@router.post("/preview", response_model=PreviewResponse)
async def preview_rename(request: PreviewRequest):
    """
    预览重命名结果

    与 /validate 共用相同逻辑，返回预期的重命名结果（不实际执行）。
    通过 run_in_executor 在线程池执行同步阻塞的 TMDB 请求，避免阻塞事件循环。

    Args:
        request: 包含 file_path 的请求
    """
    raw_path = request.file_path.strip().strip('"').strip("'")
    state = get_state_manager()
    config = state.get_config()

    async with _get_validate_semaphore():
        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                _get_validate_executor(), _do_preview, raw_path, config
            )
            return result
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"预览重命名失败: {e}")
            detail = str(e) if not isinstance(e, HTTPException) else e.detail
            return PreviewResponse(
                success=False,
                file_path=request.file_path,
                original_name=Path(request.file_path).stem,
                error=detail,
            )


def _do_validate(
    raw_path: str, config: dict, media_type: Optional[str] = None
) -> ValidateResponse:
    file_path = Path(raw_path)

    original_name = file_path.stem if file_path.suffix else file_path.name
    parse_input = raw_path
    tmdb_config = config.get("tmdb", {})

    from ...core.renamer import VideoRenamer

    tmdb_client = get_state_manager().get_tmdb_client()

    set_file_id(raw_path)
    try:
        renamer = VideoRenamer(
            tmdb_api_key=tmdb_config.get("api_key", ""),
            naming_rules=config.get("naming_rules", config.get("naming", {})),
            config=config,
        )
        if tmdb_client:
            renamer.tmdb_client = tmdb_client

        metadata = renamer.extract_metadata(parse_input, media_type_hint=media_type)
    finally:
        clear_file_id()

    title = metadata.get("show_name") or metadata.get("title") or None
    raw_year = metadata.get("year")
    year = int(raw_year) if raw_year and str(raw_year).strip().isdigit() else None
    raw_season = metadata.get("season")
    season = int(raw_season) if raw_season else None
    raw_episode = metadata.get("episode")
    episode = int(raw_episode) if raw_episode else None
    episode_title = metadata.get("episode_title") or None
    media_type = metadata.get("media_type")
    quality_tags = metadata.get("quality_tags") or None
    release_group = metadata.get("release_group") or None

    tmdb_matched = False
    tmdb_info = None
    confidence = None
    suggested_name = None
    suggested_path = None

    if metadata.get("tmdb_id"):
        tmdb_matched = True
        tmdb_info = {
            "id": metadata.get("tmdb_id"),
            "title": title or metadata.get("show_name"),
            "overview": metadata.get("overview"),
        }

    try:
        new_path = renamer.generate_new_path(
            metadata,
            original_path=file_path,
        )
        if new_path:
            suggested_path = str(new_path)
            suggested_name = str(new_path.name)
    except Exception:
        pass

    return ValidateResponse(
        success=True,
        file_path=raw_path,
        original_name=original_name,
        title=title,
        year=year,
        season=season,
        episode=episode,
        episode_title=episode_title,
        media_type=media_type,
        tmdb_matched=tmdb_matched,
        tmdb_info=tmdb_info,
        suggested_name=suggested_name,
        suggested_path=suggested_path,
        confidence=confidence,
        quality_tags=quality_tags,
        release_group=release_group,
    )


@router.post("/validate", response_model=ValidateResponse)
async def validate_scrape(request: ValidateRequest):
    """
    验证命名是否能被刮削识别（文件可不存
    在，仅测试命名解析和 TMDB 匹配）。
    通过 run_in_executor 在线程池执行同步阻塞的 TMDB 请求，避免阻塞事件循环。
    """
    raw_path = request.file_path.strip().strip('"').strip("'")
    media_type = request.media_type
    state = get_state_manager()
    config = state.get_config()

    async with _get_validate_semaphore():
        try:
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(
                _get_validate_executor(), _do_validate, raw_path, config, media_type
            )
            return result
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"验证刮削失败: {e}")
            raise HTTPException(status_code=500, detail=f"验证刮削失败: {e}")


@router.get("/browse")
async def browse_directory(path: str = ""):
    """
    浏览文件系统目录

    返回指定目录下的子目录和文件列表，用于文件选择器。

    Args:
        path: 目录路径（空字符串表示根目录）
    """
    try:
        if not path:
            import os

            if os.name == "nt":
                # Windows: 返回驱动器列表
                import string

                drives = [
                    f"{d}:\\"
                    for d in string.ascii_uppercase
                    if Path(f"{d}:\\").exists()
                ]
                return {
                    "success": True,
                    "path": "",
                    "parent": None,
                    "directories": drives,
                    "files": [],
                }
            # Linux / 容器环境：列出存在的常用媒体与下载目录，保留根目录入口
            preferred_roots = ["/downloads", "/media", "/app/strm", "/app/data"]
            roots = [p for p in preferred_roots if Path(p).exists()]
            if "/" not in roots:
                roots.append("/")
            return {
                "success": True,
                "path": "",
                "parent": None,
                "directories": roots,
                "files": [],
            }

        directory = Path(path)

        if not directory.exists():
            raise HTTPException(status_code=404, detail=f"目录不存在: {path}")

        if not directory.is_dir():
            raise HTTPException(status_code=400, detail=f"不是有效目录: {path}")

        # 获取子目录和文件
        directories = []
        files = []

        try:
            for item in directory.iterdir():
                if item.is_dir():
                    directories.append(item.name)
                elif item.is_file():
                    files.append(
                        {
                            "name": item.name,
                            "size": item.stat().st_size,
                            "extension": item.suffix.lower(),
                        }
                    )
        except PermissionError:
            raise HTTPException(status_code=403, detail=f"无权限访问目录: {path}")

        # 获取父目录（使用 as_posix() 确保 Linux 下返回正斜杠）
        parent = directory.parent.as_posix() if directory.parent != directory else None

        return {
            "success": True,
            "path": directory.as_posix(),
            "parent": parent,
            "directories": sorted(directories),
            "files": sorted(files, key=lambda x: x["name"]),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"浏览目录失败: {e}")
        raise HTTPException(status_code=500, detail=f"浏览目录失败: {e}")
