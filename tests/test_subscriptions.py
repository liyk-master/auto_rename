import os
import sys
import sqlite3
import tempfile
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from video_organizer.core.rss_picker.engine import RssPickerService
from video_organizer.core.rss_picker.subscriptions import (
    create_subscription,
    delete_subscription,
    extract_chinese_title,
    extract_cn_subtitle_from_desc,
    format_display_title,
    get_subscription,
    get_subscription_hits,
    init_subscription_tables,
    list_subscriptions,
    run_subscriptions_cycle,
    sync_subscription_hit_statuses,
    update_subscription,
)
from video_organizer.core.file_handler.handler import VideoFileHandler

TZ8 = timezone(timedelta(hours=8))


def _make_mem_db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(
        """CREATE TABLE IF NOT EXISTS candidates(
        torrent_id INTEGER PRIMARY KEY,
        title TEXT,
        size_bytes INTEGER,
        free INT,
        free2x INT,
        snatched INT,
        pub_time TEXT,
        group_key TEXT,
        verdict TEXT DEFAULT 'pending',
        reason TEXT,
        decided_at TEXT,
        qb_hash TEXT,
        domestic INT DEFAULT 0,
        media_class TEXT DEFAULT 'foreign',
        seeders INT DEFAULT 0,
        category TEXT DEFAULT 'tv',
        desc_text TEXT DEFAULT '',
        free_left_hours REAL,
        first_seen_at TEXT,
        quality_score INT DEFAULT 0
    )"""
    )
    init_subscription_tables(db)
    return db


class TestChineseTitleExtraction:
    def test_extracts_cn_from_qb_name_and_desc(self):
        title = "100 Days My Prince 2018 S01 2160p WeTV WEB-DL HEVC AAC-UBWEB"
        desc = (
            "100 Days My Prince 2018 S01 2160p WeTV WEB-DL HEVC AAC-UBWEB "
            "剩余时间： 23时24分钟 中字 完结 百日的郎君 | 全16集 | 导演: 李钟宰"
        )
        assert extract_cn_subtitle_from_desc(title, desc) == "百日的郎君"
        assert (
            extract_chinese_title(
                raw_name="[百日的郎君].100.Days.My.Prince.2018.S01.2160p",
                desc_text=desc,
                title=title,
            )
            == "百日的郎君"
        )
        disp, cn = format_display_title(
            raw_name="[百日的郎君].100.Days.My.Prince.2018", desc_text=desc, title=title
        )
        assert cn == "百日的郎君"
        assert disp.startswith("【百日的郎君】100 Days My Prince")

    def test_extracts_mixed_cn_title(self):
        title = "This Is Hyunmoo Road 2026 S01 1080p Viu WEB-DL AVC AAC-UBWEB"
        desc = (
            "This Is Hyunmoo Road 2026 S01 1080p Viu WEB-DL AVC AAC-UBWEB "
            "剩余时间： 22时33分钟 中字 完结 This is 炫茂路 | 全12集 | 导演: 이효원"
        )
        assert extract_cn_subtitle_from_desc(title, desc) == "This is 炫茂路"


class TestSubscriptionCrudAndMatching:
    def test_crud_and_duplicate_prevention(self):
        db = _make_mem_db()
        sub = create_subscription(
            db,
            {
                "tmdb_id": "255123",
                "media_type": "tv",
                "title": "风生水起",
                "english_title": "Rising Turbulence",
                "year": "2026",
                "season": 1,
                "total_episode": 24,
                "origin_country": "CN",
                "original_language": "zh",
            },
        )
        assert sub["id"] > 0
        assert sub["is_domestic"] is True
        assert sub["state"] == "R"
        assert len(list_subscriptions(db)) == 1

        try:
            create_subscription(
                db, {"tmdb_id": "255123", "media_type": "tv", "title": "风生水起", "season": 1}
            )
            assert False, "should reject duplicate tmdb_id + season"
        except ValueError:
            pass

        upd = update_subscription(db, sub["id"], {"state": "S", "keywords": "堕落之徒"})
        assert upd is not None and upd["state"] == "S" and upd["keywords"] == "堕落之徒"
        assert delete_subscription(db, sub["id"]) is True
        assert get_subscription(db, sub["id"]) is None

    def test_domestic_subscription_triggers_wash_and_immediate_upload(self):
        with tempfile.TemporaryDirectory() as td:
            svc = RssPickerService(
                {
                    "rss_picker": {
                        "enabled": True,
                        "dry_run": False,
                        "save_path": "/downloads/rss_pool",
                        "passkey": "testpk123",
                        "disk_reserve_gb": 5.0,
                    },
                    "tmdb": {},
                }
            )
            svc.db_path = os.path.join(td, "rss_picker.db")
            svc._init_db()
            svc._disk_free_gb = MagicMock(return_value=120.0)
            svc.get_cookie = MagicMock(return_value="")

            qb = MagicMock()
            qb.add_torrent.return_value = ("ABCDEF1234567890", "ok")

            with svc._connect_db() as db:
                sub = create_subscription(
                    db,
                    {
                        "tmdb_id": "255123",
                        "media_type": "tv",
                        "title": "风生水起",
                        "english_title": "Rising Turbulence",
                        "year": "2026",
                        "season": 1,
                        "total_episode": 2,
                        "origin_country": "CN",
                        "original_language": "zh",
                        "free_only": False,
                        "immediate_upload": True,
                        "wash_mode": "auto",
                        "skip_emya_dup": False,
                    },
                )
                polled = [
                    {
                        "id": 74522,
                        "title": "Rising Turbulence 2026 S01 2160p WEB-DL 60Fps MAXPLUS HDRVivid HEVC 10bit AAC-UBWEB",
                        "desc_text": "Rising Turbulence 2026 S01 剩余时间： 23时18分钟 国语 中字 HDR 分集 风生水起/堕落之徒 | 第01-02集 |",
                        "size_bytes": 7 * (1024 ** 3),
                        "pub": datetime(2026, 12, 7, 19, 0, tzinfo=TZ8),
                        "free": 0,  # 非免费也能命中（free_only=False）
                        "free2x": 0,
                        "seeders": 12,
                        "snatched": 3,
                        "category": "tv",
                        "media_class": "domestic_tv",
                        "domestic": 1,
                        "group_key": "risingturbulence|2026|S01|E001-002",
                        "free_left_hours": None,
                    },
                    {
                        "id": 99999,
                        "title": "Rising Turbulence 2026 S02E01 2160p WEB-DL-UBWEB",
                        "desc_text": "风生水起 第二季 | 第01集 |",
                        "size_bytes": 3 * (1024 ** 3),
                        "pub": datetime(2026, 12, 7, 19, 5, tzinfo=TZ8),
                        "free": 1,
                        "free2x": 0,
                        "seeders": 5,
                        "snatched": 1,
                        "category": "tv",
                        "media_class": "domestic_tv",
                        "domestic": 1,
                        "group_key": "risingturbulence|2026|S02|E001",
                        "free_left_hours": 10.0,
                    },
                ]
                qb_by_hash = {}
                res = run_subscriptions_cycle(
                    svc, qb, db, qb_by_hash, polled_items=polled, force_site_search=False
                )
                assert res["matched"] == 1
                assert res["admitted"] == 1
                qb.add_torrent.assert_called_once()
                args, kwargs = qb.add_torrent.call_args
                assert args[0] == 74522
                tags = args[2]
                assert "picker-sub" in tags
                assert "picker-ready" in tags
                assert "picker-wash" in tags
                assert "picker-bypass-emya" in tags
                assert kwargs["savepath"] == "/downloads/rss_pool/subs"

                sub_after = get_subscription(db, sub["id"])
                assert sub_after["downloaded_episodes"] == [1, 2]
                hits = get_subscription_hits(db, sub["id"])
                assert len(hits) == 1 and hits[0]["torrent_id"] == 74522

                # 模拟上传完成进入 seeding 后，全部集数追完 -> 自动完成状态 C
                qb_by_hash["abcdef1234567890"]["tags"] = "picker, picker-sub, picker-seeding"
                sync_subscription_hit_statuses(db, qb_by_hash)
                sub_done = get_subscription(db, sub["id"])
                assert sub_done["state"] == "C"

    def test_handler_reads_picker_tags_from_downloader_map(self):
        dummy = VideoFileHandler.__new__(VideoFileHandler)
        dl = MagicMock()
        dl._file_tags_map = {"/qb-downloads/rss_pool/subs/test.mkv": ["picker-sub", "picker-wash", "picker-bypass-emya"]}
        dummy._file_downloader_map = {"/qb-downloads/rss_pool/subs/test.mkv": dl}
        tags = dummy._get_picker_tags_for_file("/qb-downloads/rss_pool/subs/test.mkv")
        assert "picker-wash" in tags
        assert "picker-bypass-emya" in tags


class TestManual8086Torrents:
    def test_manual_torrent_visible_in_pool_and_wake_or_delete(self):
        with tempfile.TemporaryDirectory() as td:
            svc = RssPickerService(
                {
                    "rss_picker": {
                        "enabled": True,
                        "save_path": "/downloads/rss_pool",
                    },
                    "tmdb": {},
                }
            )
            svc.db_path = os.path.join(td, "rss_picker.db")
            svc._init_db()

            manual_t = {
                "hash": "65944e65aabbccdd",
                "name": "[多喜一家人].Still.a.Family.2026.S01.2160p.60fps.WEB-DL.HEVC.10bit.DV-QHstudIo",
                "save_path": "/downloads",
                "tags": "",
                "state": "downloading",
                "progress": 0.868,
                "size": 5 * (1024 ** 3),
                "dlspeed": 1024 * 1024,
                "upspeed": 0,
                "uploaded": 0,
                "ratio": 0.0,
                "num_seeds": 4,
                "added_on": 1700000000,
            }
            pool_t = {
                "hash": "8ce835f711223344",
                "name": "[多喜一家人].Still.a.Family.2026.S01.1080p.WEB-DL.HEVC.AAC-QHstudIo",
                "save_path": "/downloads/rss_pool",
                "tags": "picker, picker-hold",
                "state": "downloading",
                "progress": 0.667,
                "size": 2 * (1024 ** 3),
                "dlspeed": 512 * 1024,
                "upspeed": 0,
                "uploaded": 0,
                "ratio": 0.0,
                "num_seeds": 2,
                "added_on": 1700000100,
            }

            qb = MagicMock()
            qb.all_torrents.return_value = [manual_t, pool_t]
            svc._make_qb = MagicMock(return_value=qb)

            items = svc.get_pool_items()
            assert len(items) == 2
            m_item = [x for x in items if x["hash"] == "65944e65aabbccdd"][0]
            assert m_item["is_manual"] is True
            assert m_item["stage"] == "manual"
            assert m_item["cn_title"] == "多喜一家人"
            assert svc._is_pool_torrent(manual_t) is False

            # 手动立即上传：应打上 picker-manual / picker-ready / picker-bypass-emya / picker-wash 标签
            res_wake = svc.manual_action("65944e65aabbccdd", "wake")
            assert res_wake["success"] is True
            qb.add_tags.assert_called_once()
            _, added_tags = qb.add_tags.call_args[0]
            assert "picker-manual" in added_tags
            assert "picker-ready" in added_tags
            assert "picker-bypass-emya" in added_tags
            assert "picker-wash" in added_tags

            # 即使标记了 picker-manual，也不占用缓冲池统计
            manual_t["tags"] = ", ".join(added_tags)
            assert svc._is_pool_torrent(manual_t) is False

            # 直接删除
            res_del = svc.manual_action("65944e65aabbccdd", "eliminate")
            assert res_del["success"] is True
            qb.delete_torrents.assert_called_once_with(["65944e65aabbccdd"], delete_files=True)
