"""失败文件重试指数退避 + 139 上传状态锁可重入回归测试。"""
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from video_organizer.core.monitor.monitor import FileSystemMonitor
from video_organizer.upload.yun139_uploader import Yun139Uploader


def _monitor():
    m = FileSystemMonitor.__new__(FileSystemMonitor)
    m._retry_files = set()
    m._retry_meta = {}
    m._pending_files = set()
    m.event_handler = SimpleNamespace(
        _uploading_files=set(), _uploaded_files=set(), _failed_files={},
        _process_file=MagicMock(),
    )
    m.stop_event = threading.Event()
    # 每轮循环末尾的等待直接置停止，只跑一轮
    m.stop_event.wait = lambda timeout=None: m.stop_event.set()
    return m


def test_first_sighting_only_registers_backoff(tmp_path):
    f = tmp_path / "a.mkv"; f.write_bytes(b"x")
    m = _monitor()
    m._retry_files.add(str(f))
    m._retry_loop()
    m.event_handler._process_file.assert_not_called()
    meta = m._retry_meta[str(f)]
    assert meta["count"] == 1
    assert meta["next_at"] > time.time()


def test_retry_runs_after_backoff_expires(tmp_path):
    f = tmp_path / "a.mkv"; f.write_bytes(b"x")
    m = _monitor()
    m._retry_files.add(str(f))
    m._retry_meta[str(f)] = {"count": 1, "next_at": time.time() - 1}
    m._retry_loop()
    # _process_file 在新线程中调用，稍等
    for _ in range(50):
        if m.event_handler._process_file.called:
            break
        time.sleep(0.02)
    m.event_handler._process_file.assert_called_once_with(str(f))
    assert m._retry_meta[str(f)]["count"] == 2


def test_gives_up_after_max_attempts(tmp_path):
    f = tmp_path / "a.mkv"; f.write_bytes(b"x")
    m = _monitor()
    m._retry_files.add(str(f))
    m._retry_meta[str(f)] = {"count": 99, "next_at": time.time() - 1}
    m._retry_loop()
    m.event_handler._process_file.assert_not_called()
    assert str(f) not in m._retry_files
    assert str(f) not in m._retry_meta


def test_state_lock_is_reentrant(tmp_path):
    up = Yun139Uploader.__new__(Yun139Uploader)
    lock = up._get_state_lock(str(tmp_path / "a.mkv"))
    assert isinstance(lock, type(threading.RLock()))
    with lock:
        with lock:  # _load_upload_state 内嵌 _clear_upload_state 的场景
            pass
