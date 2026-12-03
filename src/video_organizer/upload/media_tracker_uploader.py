"""
Media Tracker 上传器
用于在 139 云盘上传完成后，将文件信息推送到 Media Tracker
"""

import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Optional

import requests

logger = logging.getLogger(__name__)

# 失败导出文件的默认位置（data/ 已被 gitignore）
DEFAULT_FAILED_EXPORT_PATH = "data/media_tracker_failed.json"

# 失败清单最多保留的条目数（FIFO，超出丢弃最旧的），防止 Media Tracker 长时间
# 不可用时清单无限增长、以及「每次失败重写整份文件」的写放大
MAX_FAILED_RECORDS = 5000

# 跨进程锁文件被视为陈旧（持有者已崩溃）的秒数
_LOCK_STALE_SECONDS = 60.0

# 进程内写文件锁：多个上传 worker 可能并发写同一份失败清单
_FAILED_FILE_LOCK = threading.Lock()


def _runtime_root() -> Path:
    """
    相对路径的锚点：优先项目根（含 ``src/`` 的那一层），否则回落当前工作目录。

    源码 / 可编辑安装 / Docker（``/app/src/...``）都能推出项目根；frozen 打包
    环境没有 ``src`` 布局，只能回落到 exe 所在目录（即 CWD）。
    """
    try:
        root = Path(__file__).resolve().parents[3]
        if (root / "src").is_dir():
            return root
    except (IndexError, OSError):  # pragma: no cover - 极端的安装布局
        pass
    return Path.cwd()


def resolve_runtime_path(value: str) -> Path:
    """
    把配置里的路径解析成绝对路径。

    绝对路径原样返回；相对路径锚定到项目根，避免「服务 CWD」与「手动补投脚本
    CWD」不同导致两边操作不同的失败清单文件。
    """
    path = Path(value).expanduser()
    return path if path.is_absolute() else _runtime_root() / path


@contextmanager
def _failed_file_lock(path: Path, timeout: float = 10.0):
    """
    跨进程写锁：在清单旁建 ``<清单文件>.lock``，不依赖第三方库。

    进程内的 ``_FAILED_FILE_LOCK`` 只挡同一进程的线程；服务在跑的同时手动执行
    ``scripts/retry_media_tracker_failures.py`` 时，两边会各自「读-改-写」整份
    JSON，后写的会覆盖先写的。这里再加一层文件锁。
    持有者异常退出会留下锁文件，超过 ``_LOCK_STALE_SECONDS`` 视为陈旧可抢占。

    yield 值为是否成功拿到锁（拿不到应跳过本次写入，而不是阻塞业务线程）。
    """
    lock_path = path.with_name(path.name + ".lock")
    deadline = time.monotonic() + timeout
    acquired = False

    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                # O_EXCL 保证「创建即持锁」，Windows/POSIX 均可用
                os.close(os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                acquired = True
                break
            except FileExistsError:
                try:
                    age = time.time() - lock_path.stat().st_mtime
                except FileNotFoundError:
                    continue  # 刚好被释放，立刻重试
                if age > _LOCK_STALE_SECONDS:
                    logger.warning(
                        "Media Tracker 失败清单锁文件陈旧 (%.0fs)，抢占: %s",
                        age,
                        lock_path,
                    )
                    try:
                        lock_path.unlink()
                    except FileNotFoundError:
                        pass
                    continue
                if time.monotonic() >= deadline:
                    logger.warning(
                        "等待 Media Tracker 失败清单锁超时，跳过写入: %s", lock_path
                    )
                    break
                time.sleep(0.05)
    except Exception as e:  # pragma: no cover - 磁盘/权限异常
        logger.warning("获取 Media Tracker 失败清单锁失败: %s - %s", lock_path, e)

    try:
        yield acquired
    finally:
        if acquired:
            try:
                lock_path.unlink()
            except FileNotFoundError:
                pass


class MediaTrackerUploader:
    """Media Tracker 上传器"""

    def __init__(self, config: Dict[str, Any]):
        """
        初始化 Media Tracker 上传器

        Args:
            config: media_tracker 配置字典
        """
        # 推方向的独立开关，与 [media_tracker] enabled（WS 收方向：接收 new_media
        # 事件后秒传）互不影响。只收事件、不想往 MediaTracker 写数据时保持 False。
        self.enabled = config.get("upload_enabled", False)
        self.host = config.get("host", "localhost")
        self.port = config.get("port", 8082)
        # 云盘标识：写入 MediaTracker 的 cloud 字段，最终存为 media.cloud_type
        # （string(50)，自由标签，接口不校验取值）。本项目的约定是 "139"/"189"，
        # 与 _save_rapid_json 产出的秒传 JSON、TG 频道消息里的 cloud 保持一致即可。
        self.cloud = config.get("upload_cloud", "139")
        self.token = config.get("token", "")
        self.timeout = int(config.get("upload_timeout", 30))

        # 重试配置：Media Tracker 连接 TMDB 不顺畅时会瞬时失败，需要重试。
        # upload_max_retries 为总尝试次数（>=1），upload_retry_delay 为固定退避秒数。
        max_retries = int(config.get("upload_max_retries", 3))
        self.max_retries = max_retries if max_retries >= 1 else 1
        self.retry_delay = float(config.get("upload_retry_delay", 5.0))

        # 重试全部失败后，是否把该条目导出到 JSON 文件，供后续手动补投
        self.export_failures = bool(config.get("upload_export_failures", True))
        # 相对路径锚定项目根（见 resolve_runtime_path），不随 CWD 漂移
        self.failed_export_path = resolve_runtime_path(
            config.get("upload_failed_export_path", DEFAULT_FAILED_EXPORT_PATH)
        )

        # 自动构建 API URL
        self.api_url = f"http://{self.host}:{self.port}/api/upload"

        if self.enabled and not self.token:
            logger.warning("Media Tracker 上传已启用，但未配置 token")
            self.enabled = False

    def upload(
        self,
        sha256: str,
        size: int,
        name: str,
        cloud: Optional[str] = None,
    ) -> bool:
        """
        上传文件信息到 Media Tracker（带重试）

        Media Tracker 收到推送后会去查询 TMDB 等信息，当它连接 TMDB 不顺利时
        本次请求可能失败或返回错误。这里对可重试的失败（超时、连接异常、5xx、
        408、429、接口返回非成功码）做固定退避重试；参数/鉴权类错误（其余 4xx）
        重试也不会成功，直接导出到失败清单；参数本身无效（sha256/文件名为空）
        既不请求也不导出。

        Args:
            sha256: 文件 SHA256 哈希值（64字符）
            size: 文件大小（字节）
            name: 文件名
            cloud: 云盘标识，默认使用配置中的值

        Returns:
            是否上传成功
        """
        if not self.enabled:
            logger.debug("Media Tracker 上传未启用，跳过")
            return False

        if not sha256 or len(sha256) != 64:
            logger.warning("SHA256 哈希值无效: %s", sha256)
            return False

        if not name:
            logger.warning("文件名为空，无法上传到 Media Tracker")
            return False

        cloud_id = cloud or self.cloud
        last_error = "未知错误"

        for attempt in range(1, self.max_retries + 1):
            ok, error, retryable = self._upload_once(sha256, size, name, cloud_id)
            if ok:
                if attempt > 1:
                    logger.info(
                        "✓ Media Tracker 上传重试成功: %s (第 %d/%d 次)",
                        name,
                        attempt,
                        self.max_retries,
                    )
                # 若该条目曾导出过待补投，现在补推成功 → 从清单移除
                self._remove_failure(sha256)
                return True

            last_error = error or "未知错误"

            # 不可重试（4xx 参数/鉴权错误）或已是最后一次 → 结束循环
            if not retryable:
                logger.error(
                    "Media Tracker 上传失败（不可重试，未重试）: %s - %s",
                    name,
                    last_error,
                )
                break
            if attempt >= self.max_retries:
                logger.error(
                    "Media Tracker 上传最终失败（已尝试 %d 次）: %s - %s",
                    self.max_retries,
                    name,
                    last_error,
                )
                break

            logger.warning(
                "Media Tracker 上传失败，%.0f 秒后重试 (%d/%d): %s - %s",
                self.retry_delay,
                attempt,
                self.max_retries,
                name,
                last_error,
            )
            time.sleep(self.retry_delay)

        # 重试用尽 / 不可重试：导出到 JSON，后续手动补投
        self._export_failure(
            sha256=sha256,
            size=size,
            name=name,
            cloud=cloud_id,
            error=last_error,
            # 记真实尝试次数：不可重试的 4xx 只试了 1 次，不应写成 max_retries
            attempts=attempt,
        )
        return False

    def _export_failure(
        self,
        sha256: str,
        size: int,
        name: str,
        cloud: str,
        error: str,
        attempts: int,
    ) -> None:
        """
        把失败的条目追加到失败清单 JSON 文件，供后续手动补投。

        文件是一个 JSON 数组，每项包含重新提交所需的完整 payload
        （sha256/size/name/cloud）以及失败上下文（error/attempts/failed_at）。
        同一 sha256 已存在时只更新其失败信息，不重复追加；条目数超过
        ``MAX_FAILED_RECORDS`` 时丢弃最旧的。导出失败本身不影响主流程（仅记日志）。
        """
        if not self.export_failures:
            return

        entry = {
            "sha256": sha256,
            "size": size,
            "name": name,
            "cloud": cloud,
            "error": error,
            "attempts": attempts,
            "failed_at": datetime.now().isoformat(timespec="seconds"),
        }

        try:
            with _FAILED_FILE_LOCK:
                with _failed_file_lock(self.failed_export_path) as locked:
                    if not locked:
                        return
                    records = self._load_failed_records()
                    # 按 sha256 去重（同一条重复失败时覆盖旧的失败信息）
                    for i, rec in enumerate(records):
                        if rec.get("sha256") == sha256:
                            records[i] = entry
                            break
                    else:
                        records.append(entry)

                    if len(records) > MAX_FAILED_RECORDS:
                        dropped = len(records) - MAX_FAILED_RECORDS
                        records = records[dropped:]
                        logger.warning(
                            "Media Tracker 失败清单超过上限 %d 条，丢弃最旧 %d 条",
                            MAX_FAILED_RECORDS,
                            dropped,
                        )

                    self._write_failed_records(records)
            logger.info(
                "📝 Media Tracker 失败条目已导出待补投: %s (%s)",
                name,
                self.failed_export_path,
            )
        except Exception as e:
            logger.error(
                "导出 Media Tracker 失败条目出错: %s - %s", name, e, exc_info=True
            )

    def _remove_failure(self, sha256: str) -> None:
        """
        补推成功后从失败清单移除该 sha256 的条目（不存在则不写盘）。

        与 ``upload_export_failures`` 无关：开关只在「失败时写清单」起作用，
        清单里已有的历史条目仍然要在补推成功后被清掉。
        """
        if not self.failed_export_path.exists():
            return
        try:
            with _FAILED_FILE_LOCK:
                with _failed_file_lock(self.failed_export_path) as locked:
                    if not locked:
                        return
                    records = self._load_failed_records()
                    kept = [r for r in records if r.get("sha256") != sha256]
                    if len(kept) == len(records):
                        return
                    self._write_failed_records(kept)
            logger.info(
                "✓ 已从 Media Tracker 失败清单移除补推成功项: %s",
                sha256[:16] + "...",
            )
        except Exception as e:
            logger.error(
                "移除 Media Tracker 失败条目出错: %s - %s", sha256, e, exc_info=True
            )

    def _write_failed_records(self, records: list) -> None:
        """原子写入失败清单（先写临时文件再 replace），避免中途崩溃留下半截 JSON。"""
        self.failed_export_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.failed_export_path.with_name(
            self.failed_export_path.name + ".tmp"
        )
        tmp_path.write_text(
            json.dumps(records, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(str(tmp_path), str(self.failed_export_path))

    def _load_failed_records(self) -> list:
        """读取失败清单 JSON，文件不存在或损坏时返回空列表。"""
        if not self.failed_export_path.exists():
            return []
        try:
            data = json.loads(self.failed_export_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception as e:
            logger.warning("读取 Media Tracker 失败清单损坏，将重建: %s", e)
            return []

    def _upload_once(
        self,
        sha256: str,
        size: int,
        name: str,
        cloud_id: str,
    ) -> tuple:
        """
        单次推送尝试。

        Returns:
            (是否成功, 失败原因描述, 是否值得重试)。
            成功时后两项为 ``("", False)``。
        """
        try:
            payload = {
                "sha256": sha256,
                "size": size,
                "name": name,
                "cloud": cloud_id,
            }

            headers = {
                "Content-Type": "application/json",
            }

            # 如果配置了 token，使用 X-API-Key 请求头
            if self.token:
                headers["X-API-Key"] = self.token

            logger.info(
                "上传文件信息到 Media Tracker: %s (SHA256: %s, 大小: %d bytes, 云盘: %s)",
                name,
                sha256[:16] + "...",
                size,
                cloud_id,
            )

            response = requests.post(
                self.api_url,
                json=payload,
                headers=headers,
                timeout=self.timeout,
            )

            # 先按状态码判断：4xx 是参数/鉴权问题，重试没有意义
            # （408 请求超时、429 限流除外）；5xx 视作服务端瞬时故障，值得重试。
            if response.status_code >= 400:
                body = (response.text or "")[:200].replace("\n", " ")
                retryable = response.status_code >= 500 or response.status_code in (
                    408,
                    429,
                )
                return (
                    False,
                    f"HTTP {response.status_code}: {body}".strip(),
                    retryable,
                )

            result = response.json()

            # 检查响应
            if result.get("code") == 0 or result.get("success"):
                data = result.get("data", {})
                batch_id = data.get("batch_id", "")
                total = data.get("total", 0)
                logger.info(
                    "✓ Media Tracker 上传成功: %s (batch_id: %s, total: %d)",
                    name,
                    batch_id,
                    total,
                )
                return True, "", False

            error_msg = result.get("message", "未知错误")
            # 接口返回业务失败码（Media Tracker 自己查 TMDB 不顺）→ 值得重试
            return False, f"接口返回失败: {error_msg}", True

        except requests.exceptions.Timeout:
            return False, "请求超时", True
        except requests.exceptions.RequestException as e:
            return False, f"请求失败: {e}", True
        except Exception as e:
            logger.error("Media Tracker 上传异常: %s - %s", name, e, exc_info=True)
            return False, f"异常: {e}", True
