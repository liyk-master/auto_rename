"""qBittorrent 下载守卫测试（体积/停滞/年份/集级查重/磁盘水位，默认全关）。"""

import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from video_organizer.core.downloader.qbittorrent_monitor import QBittorrentMonitor

GB = 1024 ** 3


def make_monitor():
    m = QBittorrentMonitor(lambda p: None, rpc_url="http://qb:8080/api/v2")
    m.session = MagicMock()
    m.session.post.return_value = MagicMock(status_code=200)
    return m


def torrent(**kw):
    base = {
        "hash": "abc123",
        "name": "Some Show 2026 S01E01 2160p WEB-DL",
        "progress": 0.5,
        "size": 5 * GB,
        "save_path": "/downloads/rss",
        "state": "downloading",
        "dlspeed": 1024 * 1024,
        "time_active": 3600,
        "downloaded": GB,
        "added_on": int(time.time()) - 3600,
        "tags": "",
    }
    base.update(kw)
    return base


class TestDefaultsOff:
    def test_all_guards_disabled_by_default(self):
        m = make_monitor()
        assert m.disk_free_guard_gb == 0
        assert m.max_torrent_size_gb == 0
        assert m.episode_dup_guard is False
        assert m.stall_guard_hours == 0
        assert m.year_guard_year == 0
        assert m.tmdb_api_key == ""
        m._disk_guard_check()
        m.session.post.assert_not_called()


class TestSizeGuard:
    def test_oversize_deleted(self):
        m = make_monitor()
        m.max_torrent_size_gb = 15
        assert m._size_guard_check(torrent(size=20 * GB)) == "deleted"
        args, kwargs = m.session.post.call_args
        assert args[0].endswith("/torrents/delete")
        assert kwargs["data"]["deleteFiles"] == "true"

    def test_within_limit_passes(self):
        m = make_monitor()
        m.max_torrent_size_gb = 15
        assert m._size_guard_check(torrent(size=10 * GB)) == "pass"
        m.session.post.assert_not_called()

    def test_save_path_scope(self):
        m = make_monitor()
        m.max_torrent_size_gb = 15
        m.size_guard_save_paths = "/downloads/rss"
        assert m._size_guard_check(
            torrent(size=20 * GB, save_path="/downloads/manual")
        ) == "pass"
        m.session.post.assert_not_called()

    def test_paused_compliant_started_when_opted_in(self):
        m = make_monitor()
        m.max_torrent_size_gb = 15
        m.size_guard_auto_start = True
        assert m._size_guard_check(torrent(size=10 * GB, state="pausedDL")) == "started"

    def test_paused_not_started_by_default(self):
        # 用户手动暂停的合规种子默认不被自动启动
        m = make_monitor()
        m.max_torrent_size_gb = 15
        assert m._size_guard_check(torrent(size=10 * GB, state="pausedDL")) == "pass"
        m.session.post.assert_not_called()


class TestStallGuard:
    def test_slow_active_deleted(self):
        m = make_monitor()
        m.stall_guard_hours = 1.5
        m.stall_guard_min_speed_kbps = 100
        t = torrent(dlspeed=1024, time_active=2 * 3600, downloaded=2 * 3600 * 1024)
        assert m._stall_guard_check(t) == "deleted"

    def test_fast_passes(self):
        m = make_monitor()
        m.stall_guard_hours = 1.5
        assert m._stall_guard_check(torrent()) == "pass"
        m.session.post.assert_not_called()

    def test_queued_passes(self):
        m = make_monitor()
        m.stall_guard_hours = 1.5
        t = torrent(state="queuedDL", dlspeed=0, time_active=10 * 3600, downloaded=0)
        assert m._stall_guard_check(t) == "pass"


class TestYearGuard:
    def test_no_tmdb_key_passes(self):
        m = make_monitor()
        m.year_guard_year = 2026
        m.tmdb_api_key = ""
        assert m._year_guard_check(torrent(name="Old Movie 1999 2160p")) == "pass"
        m.session.post.assert_not_called()

    def test_size_exempt_passes(self):
        m = make_monitor()
        m.year_guard_year = 2026
        m.tmdb_api_key = "test-key"
        m.year_guard_size_exempt_bytes = 15 * GB
        assert m._year_guard_check(torrent(size=10 * GB)) == "pass"

    def test_block_verdict_deleted(self):
        m = make_monitor()
        m.year_guard_year = 2026
        m.tmdb_api_key = "test-key"
        with patch.object(m, "_tmdb_year_verdict", return_value="block"):
            assert m._year_guard_check(torrent(name="Old Movie 1999 2160p")) == "deleted"

    def test_pass_verdict_kept(self):
        m = make_monitor()
        m.year_guard_year = 2026
        m.tmdb_api_key = "test-key"
        with patch.object(m, "_tmdb_year_verdict", return_value="pass"):
            assert m._year_guard_check(torrent()) == "pass"
        m.session.post.assert_not_called()


    def test_tmdb_search_failure_never_blocks(self):
        # TMDB 请求失败（网络异常）时放行，绝不能因查不了就删种
        m = make_monitor()
        m.year_guard_year = 2026
        m.tmdb_api_key = "test-key"
        m.session.get.side_effect = ConnectionError("tmdb unreachable")
        assert m._year_guard_check(torrent(name="Some Movie 2026 2160p")) == "pass"
        m.session.post.assert_not_called()


class TestEpisodeDupGuard:
    def test_same_episode_later_deleted(self):
        m = make_monitor()
        m.episode_dup_guard = True
        older = torrent(hash="old", added_on=int(time.time()) - 7200)
        newer = torrent(hash="new", added_on=int(time.time()) - 60)
        with patch.object(m, "_get_torrent_files", return_value=[
            {"name": "Some Show 2026 S01E01 2160p WEB-DL.mkv"}
        ]), patch.object(m, "_load_completed_episode_keys", return_value=[]):
            assert m._episode_dup_check(newer, [older, newer]) == "deleted"

    def test_first_arrival_kept(self):
        m = make_monitor()
        m.episode_dup_guard = True
        older = torrent(hash="old", added_on=int(time.time()) - 7200)
        with patch.object(m, "_get_torrent_files", return_value=[
            {"name": "Some Show 2026 S01E01 2160p WEB-DL.mkv"}
        ]), patch.object(m, "_load_completed_episode_keys", return_value=[]):
            assert m._episode_dup_check(older, [older]) == "pass"


class TestDiskGuard:
    def test_low_disk_pauses_downloads(self):
        m = make_monitor()
        m.disk_free_guard_gb = 20
        m.disk_guard_paths = "/"
        usage = MagicMock(free=10 * GB)
        with patch(
            "video_organizer.core.downloader.qbittorrent_monitor.shutil.disk_usage",
            return_value=usage,
        ), patch.object(m, "_get_completed_torrents", return_value=[
            torrent(hash="h1", state="downloading"),
            torrent(hash="h2", state="uploading", progress=1),
        ]):
            m._disk_guard_check()
        assert m._disk_guard_low is True
        endpoints = [c.args[0] for c in m.session.post.call_args_list]
        assert any(e.endswith("/torrents/addTags") for e in endpoints)
        assert any(e.endswith("/torrents/stop") for e in endpoints)

    def test_recovered_disk_resumes(self):
        m = make_monitor()
        m.disk_free_guard_gb = 20
        m.disk_guard_paths = "/"
        m._disk_guard_low = True
        usage = MagicMock(free=40 * GB)
        m.session.get.return_value = MagicMock(
            status_code=200, json=lambda: [torrent(hash="h1", state="pausedDL")]
        )
        with patch(
            "video_organizer.core.downloader.qbittorrent_monitor.shutil.disk_usage",
            return_value=usage,
        ):
            m._disk_guard_check()
        assert m._disk_guard_low is False
        endpoints = [c.args[0] for c in m.session.post.call_args_list]
        assert any(e.endswith("/torrents/start") for e in endpoints)
        assert any(e.endswith("/torrents/removeTags") for e in endpoints)


class TestFactoryInjection:
    def test_guard_config_injected(self):
        from video_organizer.core.downloader.factory import DownloaderMonitorFactory

        config = {
            "rpc_url": "http://qb:8080/api/v2",
            "max_torrent_size_gb": "15",
            "size_guard_save_paths": "/downloads/rss",
            "disk_free_guard_gb": "20",
            "episode_dup_guard": "true",
            "stall_guard_hours": "1.5",
            "year_guard_year": "2026",
            "year_guard_size_exempt_gb": "15",
            "tmdb_api_key": "test-key",
        }
        monitor = DownloaderMonitorFactory.create_monitor(
            "qbittorrent", lambda p: None, config
        )
        assert monitor.max_torrent_size_gb == 15
        assert monitor.size_guard_save_paths == "/downloads/rss"
        assert monitor.disk_free_guard_gb == 20
        assert monitor.episode_dup_guard is True
        assert monitor.stall_guard_hours == 1.5
        assert monitor.year_guard_year == 2026
        assert monitor.year_guard_size_exempt_bytes == 15 * GB
        assert monitor.tmdb_api_key == "test-key"
