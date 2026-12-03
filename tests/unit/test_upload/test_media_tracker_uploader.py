"""
MediaTrackerUploader 回归测试

覆盖点（均为线上踩过的坑）：
- 推方向开关 upload_enabled 与 [media_tracker] enabled 互不影响
- 可重试失败（超时/连接异常/5xx/408/429/业务失败码）重试，失败后导出待补投
- 不可重试失败（4xx 参数/鉴权）只请求一次就导出
- 失败清单按 sha256 去重、有上限（FIFO）、补推成功后移除（与导出开关无关）
- 相对路径锚定项目根，不随进程 CWD 漂移
- 跨进程锁：陈旧锁可抢占，锁被占用时跳过写入不阻塞业务
"""

import functools
import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from video_organizer.upload import media_tracker_uploader as mtu
from video_organizer.upload.media_tracker_uploader import (
    MAX_FAILED_RECORDS,
    MediaTrackerUploader,
    resolve_runtime_path,
)

SHA = "a" * 64
SHA2 = "b" * 64


@pytest.fixture
def export_path(tmp_path):
    return tmp_path / "failed.json"


@pytest.fixture
def uploader(export_path):
    return MediaTrackerUploader(
        {
            "enabled": True,
            "upload_enabled": True,
            "token": "tk",
            "upload_cloud": "139",
            "upload_max_retries": 2,
            "upload_retry_delay": 0,
            "upload_failed_export_path": str(export_path),
        }
    )


def _resp(status_code=200, payload=None, text=""):
    r = MagicMock()
    r.status_code = status_code
    r.text = text
    r.json.return_value = payload if payload is not None else {"code": 0, "data": {}}
    return r


def _records(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class TestSwitch:
    def test_enabled_alone_does_not_push(self, monkeypatch):
        """只开收方向（enabled）时不得推送——推方向只认 upload_enabled。"""
        u = MediaTrackerUploader(
            {"enabled": True, "upload_enabled": False, "token": "tk"}
        )
        post = MagicMock()
        monkeypatch.setattr(mtu.requests, "post", post)
        assert u.upload(sha256=SHA, size=1, name="a.mkv") is False
        post.assert_not_called()

    def test_upload_enabled_alone_pushes(self, monkeypatch):
        """只开推方向（upload_enabled）时照常推送。"""
        u = MediaTrackerUploader(
            {
                "enabled": False,
                "upload_enabled": True,
                "token": "tk",
                "upload_retry_delay": 0,
            }
        )
        post = MagicMock(return_value=_resp())
        monkeypatch.setattr(mtu.requests, "post", post)
        assert u.upload(sha256=SHA, size=1, name="a.mkv") is True
        assert post.call_count == 1

    def test_cloud_defaults_to_139(self):
        u = MediaTrackerUploader({"upload_enabled": True, "token": "tk"})
        assert u.cloud == "139"


class TestRetry:
    def test_timeout_then_success(self, uploader, export_path, monkeypatch):
        post = MagicMock(side_effect=[mtu.requests.exceptions.Timeout(), _resp()])
        monkeypatch.setattr(mtu.requests, "post", post)
        assert uploader.upload(sha256=SHA, size=1, name="a.mkv") is True
        assert post.call_count == 2
        # 成功后不得留下失败记录
        assert not export_path.exists() or _records(export_path) == []

    def test_server_error_exhausts_retries_and_exports(
        self, uploader, export_path, monkeypatch
    ):
        post = MagicMock(return_value=_resp(status_code=502, text="bad gateway"))
        monkeypatch.setattr(mtu.requests, "post", post)
        assert uploader.upload(sha256=SHA, size=7, name="a.mkv") is False
        assert post.call_count == uploader.max_retries
        recs = _records(export_path)
        assert len(recs) == 1
        assert recs[0]["sha256"] == SHA
        assert recs[0]["size"] == 7
        assert recs[0]["cloud"] == "139"
        assert "HTTP 502" in recs[0]["error"]

    def test_4xx_not_retried(self, uploader, export_path, monkeypatch):
        """401/400 这类错误重试也不会成功，只请求一次。"""
        post = MagicMock(return_value=_resp(status_code=401, text="unauthorized"))
        monkeypatch.setattr(mtu.requests, "post", post)
        assert uploader.upload(sha256=SHA, size=1, name="a.mkv") is False
        assert post.call_count == 1
        recs = _records(export_path)
        assert len(recs) == 1
        # 真实尝试次数应为 1（而不是 max_retries）
        assert recs[0]["attempts"] == 1

    @pytest.mark.parametrize("status", [408, 429])
    def test_408_and_429_are_retried(self, uploader, monkeypatch, status):
        post = MagicMock(return_value=_resp(status_code=status, text="retry me"))
        monkeypatch.setattr(mtu.requests, "post", post)
        assert uploader.upload(sha256=SHA, size=1, name="a.mkv") is False
        assert post.call_count == uploader.max_retries

    def test_business_failure_code_retried(self, uploader, monkeypatch):
        """接口返回 code!=0（MT 自己查 TMDB 失败）属于可重试。"""
        post = MagicMock(
            return_value=_resp(payload={"code": 5001, "message": "tmdb timeout"})
        )
        monkeypatch.setattr(mtu.requests, "post", post)
        assert uploader.upload(sha256=SHA, size=1, name="a.mkv") is False
        assert post.call_count == uploader.max_retries

    def test_invalid_params_never_request(self, uploader, monkeypatch):
        post = MagicMock()
        monkeypatch.setattr(mtu.requests, "post", post)
        assert uploader.upload(sha256="short", size=1, name="a.mkv") is False
        assert uploader.upload(sha256=SHA, size=1, name="") is False
        post.assert_not_called()


class TestFailureList:
    def test_dedup_by_sha256(self, uploader, export_path, monkeypatch):
        monkeypatch.setattr(
            mtu.requests,
            "post",
            MagicMock(side_effect=mtu.requests.exceptions.ConnectionError()),
        )
        for _ in range(3):
            uploader.upload(sha256=SHA, size=1, name="a.mkv")
        recs = _records(export_path)
        assert len(recs) == 1
        assert recs[0]["sha256"] == SHA

    def test_capped_fifo(self, uploader, export_path, monkeypatch):
        monkeypatch.setattr(mtu, "MAX_FAILED_RECORDS", 2)
        monkeypatch.setattr(
            mtu.requests,
            "post",
            MagicMock(side_effect=mtu.requests.exceptions.ConnectionError()),
        )
        for i in range(3):
            uploader.upload(sha256=f"{i:064d}", size=1, name=f"{i}.mkv")
        recs = _records(export_path)
        assert len(recs) == 2
        # 最旧的 0 被丢弃
        assert [r["name"] for r in recs] == ["1.mkv", "2.mkv"]
        assert MAX_FAILED_RECORDS >= 2

    def test_success_removes_existing_record_even_if_export_disabled(
        self, export_path, monkeypatch
    ):
        export_path.write_text(
            json.dumps([{"sha256": SHA, "name": "a.mkv"}]), encoding="utf-8"
        )
        u = MediaTrackerUploader(
            {
                "upload_enabled": True,
                "token": "tk",
                "upload_export_failures": False,
                "upload_failed_export_path": str(export_path),
                "upload_retry_delay": 0,
            }
        )
        monkeypatch.setattr(mtu.requests, "post", MagicMock(return_value=_resp()))
        assert u.upload(sha256=SHA, size=1, name="a.mkv") is True
        assert _records(export_path) == []

    def test_export_disabled_does_not_write(self, export_path, monkeypatch):
        u = MediaTrackerUploader(
            {
                "upload_enabled": True,
                "token": "tk",
                "upload_export_failures": False,
                "upload_failed_export_path": str(export_path),
                "upload_max_retries": 1,
            }
        )
        monkeypatch.setattr(
            mtu.requests, "post", MagicMock(return_value=_resp(status_code=500))
        )
        assert u.upload(sha256=SHA, size=1, name="a.mkv") is False
        assert not export_path.exists()

    def test_corrupted_file_rebuilt(self, uploader, export_path, monkeypatch):
        export_path.write_text("{not json", encoding="utf-8")
        monkeypatch.setattr(
            mtu.requests,
            "post",
            MagicMock(side_effect=mtu.requests.exceptions.ConnectionError()),
        )
        assert uploader.upload(sha256=SHA, size=1, name="a.mkv") is False
        assert [r["sha256"] for r in _records(export_path)] == [SHA]


class TestPathAnchoring:
    def test_relative_path_anchored_to_project_root(self, tmp_path, monkeypatch):
        """CWD 变了也不能改变清单文件落点（否则服务与补投脚本各写一份）。"""
        monkeypatch.chdir(tmp_path)
        resolved = resolve_runtime_path("data/media_tracker_failed.json")
        assert resolved.is_absolute()
        assert resolved == mtu._runtime_root() / "data/media_tracker_failed.json"
        assert str(tmp_path) not in str(resolved)

    def test_absolute_path_untouched(self):
        abs_path = Path("C:/tmp/x.json") if mtu.os.name == "nt" else Path("/tmp/x.json")
        assert resolve_runtime_path(str(abs_path)) == abs_path

    def test_uploader_resolves_configured_relative_path(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        u = MediaTrackerUploader(
            {
                "upload_enabled": True,
                "token": "tk",
                "upload_failed_export_path": "data/x.json",
            }
        )
        assert u.failed_export_path.is_absolute()
        assert u.failed_export_path == mtu._runtime_root() / "data/x.json"


class TestFileLock:
    def test_stale_lock_stealed(self, uploader, export_path, monkeypatch):
        lock_path = export_path.with_name(export_path.name + ".lock")
        lock_path.write_text("", encoding="utf-8")
        old = time.time() - (mtu._LOCK_STALE_SECONDS + 10)
        mtu.os.utime(str(lock_path), (old, old))
        monkeypatch.setattr(
            mtu.requests,
            "post",
            MagicMock(side_effect=mtu.requests.exceptions.ConnectionError()),
        )
        assert uploader.upload(sha256=SHA, size=1, name="a.mkv") is False
        assert [r["sha256"] for r in _records(export_path)] == [SHA]
        # 锁在写完后就释放了
        assert not lock_path.exists()

    def test_held_lock_skips_write_without_blocking(
        self, uploader, export_path, monkeypatch
    ):
        lock_path = export_path.with_name(export_path.name + ".lock")
        lock_path.write_text("", encoding="utf-8")
        # 缩短等锁超时，避免测试白等 10s（被测语义：拿不到锁就放弃写入）
        monkeypatch.setattr(
            mtu,
            "_failed_file_lock",
            functools.partial(mtu._failed_file_lock, timeout=0.2),
        )
        monkeypatch.setattr(
            mtu.requests,
            "post",
            MagicMock(side_effect=mtu.requests.exceptions.ConnectionError()),
        )
        t0 = time.monotonic()
        assert uploader.upload(sha256=SHA, size=1, name="a.mkv") is False
        assert time.monotonic() - t0 < 5
        assert not export_path.exists()
        # 别人的锁不能被我们删掉
        assert lock_path.exists()
