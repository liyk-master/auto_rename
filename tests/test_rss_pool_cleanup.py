import os
import sys
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from video_organizer.core.rss_picker.engine import (
    _BAD_RELEASE_RE,
    _has_supported_media_in_torrent,
    _infer_emya_lookup_vtypes,
    parse_episode_group,
    RssPickerService,
)
from video_organizer.core.downloader.qbittorrent_monitor import QBittorrentMonitor
from video_organizer.core.file_handler.handler import VideoFileHandler


def _bencode_torrent(name: str, files=None) -> bytes:
    def b_str(s: str) -> bytes:
        b = s.encode("utf-8")
        return f"{len(b)}:".encode() + b

    info_parts = [b"d"]
    if files is None:
        info_parts.extend([b"6:lengthi1000e", b"4:name", b_str(name)])
    else:
        info_parts.append(b"5:filesl")
        for parts, sz in files:
            info_parts.append(b"d")
            info_parts.append(f"6:lengthi{sz}e".encode())
            info_parts.append(b"4:pathl")
            for p in parts:
                info_parts.append(b_str(p))
            info_parts.append(b"ee")
        info_parts.append(b"e")
        info_parts.extend([b"4:name", b_str(name)])
    info_parts.append(b"e")
    return b"d4:info" + b"".join(info_parts) + b"e"


class TestRssPickerMovieAndDiscFiltering:
    def test_bad_release_regex_filters_untouched_disc_not_mkv_bluray(self):
        assert _BAD_RELEASE_RE.search(
            "Red Sea 2016 2160p UHD Blu-ray HEVC DTS-HD MA 5.1-UNTOUCHED"
        )
        assert _BAD_RELEASE_RE.search(
            "Reflections: Iceland 2016 2160p GER UHD Blu-ray HEVC DTS-HD MA 5.1-UNTOUCHED"
        )
        assert _BAD_RELEASE_RE.search(
            "Some Film 2020 COMPLETE.UHD.BLURAY-GROUP"
        )
        assert not _BAD_RELEASE_RE.search(
            "Ocean's Twelve 2004 2160p USA UHD Blu-Ray x265 10bit HDR10 DTS-HD MA 5.1-UBits"
        )
        assert not _BAD_RELEASE_RE.search(
            "Some Movie 2024 1080p BluRay x264-GROUP"
        )

    def test_has_supported_media_in_torrent(self):
        bdmv_raw = _bencode_torrent(
            "Red.Sea.2016.COMPLETE.UHD.BLURAY-UNTOUCHED",
            [
                (["BDMV", "index.bdmv"], 120),
                (["BDMV", "STREAM", "00001.m2ts"], 20000000000),
            ],
        )
        mkv_raw = _bencode_torrent("Some.Movie.2025.2160p.WEB-DL.mkv")
        assert _has_supported_media_in_torrent(bdmv_raw) is False
        assert _has_supported_media_in_torrent(mkv_raw) is True

    def test_infer_emya_lookup_vtypes_for_anime_and_doc(self):
        assert _infer_emya_lookup_vtypes(
            "anime", "S01", "whole", "Aztec Batman Clash of Empires 2025 2160p", "阿兹特克蝙蝠侠"
        ) == ["movie", "tv"]
        assert _infer_emya_lookup_vtypes(
            "anime", "S02", "whole", "Adventure Time Fionna and Cake 2025 S02 1080p", "全10集"
        ) == ["tv", "movie"]
        assert _infer_emya_lookup_vtypes(
            "doc", "S01", "whole", "Terrell & T O 2026 2160p AMZN", "双面T.O."
        ) == ["movie", "tv"]
        assert _infer_emya_lookup_vtypes(
            "tv", "S02", "whole", "30 Coins 2023 S02 1080p", "全8集"
        ) == ["tv"]

    def test_check_emya_library_matches_anime_movie_in_emya(self):
        with tempfile.TemporaryDirectory() as td:
            svc = RssPickerService(
                {
                    "rss_picker": {"enabled": True, "emya_dedup_enabled": True, "save_path": f"{td}/rss_pool"},
                    "processing": {"resolution_dedup": True},
                    "tmdb": {},
                }
            )
            db = sqlite3.connect(":memory:")
            db.row_factory = sqlite3.Row
            svc._init_db_conn = None
            seen_vtypes = []

            def fake_resolve(db_conn, title, year, vtype, season_num=None, extra_names=None):
                seen_vtypes.append(vtype)
                return ("987400", 0) if vtype == "movie" else (None, 0)

            def fake_query_db(tmdb_id, names, year, vtype, season_num, ep_span):
                if vtype == "movie" and tmdb_id == "987400":
                    return {
                        "found": True,
                        "items": [
                            {
                                "name": "2160p.HDR10.DTS",
                                "file_size": 13 * 1024 ** 3,
                                "file_resolution": "2160p",
                                "file_matadata": None,
                                "path_url": "",
                            }
                        ],
                        "ep_map": {},
                    }
                return {"found": False, "items": [], "ep_map": {}}

            svc._resolve_tmdb_cached = fake_resolve
            svc._query_emya_db_media = fake_query_db
            res = svc._check_emya_library(
                db,
                title="Aztec Batman Clash of Empires 2025 2160p HMAX WEB-DL DoVi HEVC 10bit DDP5.1 2Audios-UBWEB",
                desc="阿兹特克蝙蝠侠: 帝国冲突",
                category="anime",
                media_class="anime",
                size_bytes=2888365506,
            )
            assert seen_vtypes == ["movie"]
            assert res["skip"] is True
            assert res["in_emya"] is True


class TestPoolCleanupBehavior:
    def test_handler_distinguishes_rss_pool_paths(self):
        dummy = VideoFileHandler.__new__(VideoFileHandler)
        dummy.config = {"rss_picker": {"save_path": "/downloads/rss_pool"}}
        dummy.path_mappings = {"/downloads": "/qb-downloads"}

        assert dummy._is_rss_pool_path("/qb-downloads/rss_pool/movie.mkv") is True
        assert dummy._is_rss_pool_path("/downloads/rss_pool/show/ep01.mkv") is True
        assert dummy._is_rss_pool_path("/qb-downloads/峡湾.Fjord.2026/fjord.mkv") is False
        assert dummy._is_rss_pool_path("/downloads/峡湾.Fjord.2026/fjord.mkv") is False

    def test_qb_monitor_excludes_subtitles_and_cleans_empty_picker_torrent(self):
        exts = (".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".strm", ".srt", ".ass")
        assert QBittorrentMonitor._is_video_filename("movie.mkv", exts) is True
        assert QBittorrentMonitor._is_video_filename("sub.chs.ass", exts) is False
        assert QBittorrentMonitor._is_video_filename("BDMV/STREAM/00001.m2ts", exts) is False

        mon = QBittorrentMonitor(lambda p: True, rpc_url="http://127.0.0.1:9/api/v2", supported_extensions=exts)
        mon._get_picker_min_seed_hours = MagicMock(return_value=0.0)
        mon.session = MagicMock()
        mon.session.post.return_value = MagicMock(status_code=200)
        with patch.object(QBittorrentMonitor, "_update_picker_candidate_state") as mock_upd:
            ok = mon._cleanup_empty_picker_torrent(
                {"hash": "deadbeef1234", "name": "Red.Sea.2016.COMPLETE.UHD.BLURAY-UNTOUCHED"}
            )
        assert ok is True
        mon.session.post.assert_called_once()
        mock_upd.assert_called_once_with("deadbeef1234", "eliminated", "no_supported_videos")


class TestEpisodeRangeParsing:
    """连集包必须解析为集段键，否则订阅进度/洗版分组会把整包当一集。"""

    def test_sxxexx_range_pack(self):
        title = "Liao Zhai 2026 S01E04-S01E07 2160p WeTV WEB-DL H265 AAC-UBWEB"
        assert parse_episode_group(title)[2:] == ("S01", "E004-007")

    def test_range_variants(self):
        assert parse_episode_group("Show 2026 S01E09-E10 2160p")[3] == "E009-010"
        assert parse_episode_group("Show 2026 S01E04-07 1080p")[3] == "E004-007"
        assert parse_episode_group("Show 2026 S01E04E05 1080p")[3] == "E004-005"
        assert parse_episode_group("聊斋 第09-10集 2160p")[3] == "E009-010"
        assert parse_episode_group("Show E04-E07 1080p")[3] == "E004-007"

    def test_single_episode_not_a_range(self):
        assert parse_episode_group("Show 2026 S01E04 2160p WEB-DL")[3] == "E004"
        # 分辨率不能被误读为连集终点
        assert parse_episode_group("Show 2026 S01E04-2160p WEB-DL")[3] == "E004"
