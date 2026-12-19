"""洗码白名单门控与孤儿副本回收测试

覆盖：
- only_languages / only_media_types 白名单命中与不命中
- exclude_genres 单独配置即生效（动漫排除，含 genres / sub_category / 路径）
- 三项全空 = 不限制（默认行为不变）
- HashWasher.cleanup(None) 不崩溃
- 孤儿副本回收不删活跃副本
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from video_organizer.core.file_handler.handler import VideoFileHandler
from video_organizer.core.hash_washer import HashWasher


def _handler(only_languages="", only_media_types="", exclude_genres=""):
    h = object.__new__(VideoFileHandler)
    h.hash_wash_only_languages = only_languages
    h.hash_wash_only_media_types = only_media_types
    h.hash_wash_exclude_genres = exclude_genres
    return h


class TestHashWashGate:
    def test_no_filter_allows_everything(self):
        h = _handler()
        ok, _ = h._hash_wash_allowed(
            {"original_language": "en", "media_type": "movie"}, "movie", "Film", "/x/Film.mkv"
        )
        assert ok

    def test_language_whitelist_hit_and_miss(self):
        h = _handler(only_languages="zh")
        ok, _ = h._hash_wash_allowed(
            {"original_language": "zh", "media_type": "tv"}, "tv", "国产剧", "/x/a.mkv"
        )
        assert ok
        ok, reason = h._hash_wash_allowed(
            {"original_language": "en", "media_type": "tv"}, "tv", "Foreign", "/x/a.mkv"
        )
        assert not ok and reason

    def test_chinese_title_without_language_passes_zh_whitelist(self):
        h = _handler(only_languages="zh")
        ok, _ = h._hash_wash_allowed(
            {"media_type": "tv", "show_name": "庆余年"}, "tv", "庆余年", "/x/a.mkv"
        )
        assert ok

    def test_media_type_whitelist(self):
        h = _handler(only_media_types="tv")
        assert h._hash_wash_allowed({"media_type": "tv"}, "tv", "剧", "/x/a.mkv")[0]
        assert not h._hash_wash_allowed({"media_type": "movie"}, "movie", "片", "/x/a.mkv")[0]

    def test_exclude_genres_alone_takes_effect(self):
        """单独配 exclude_genres（语言/类型白名单为空）也必须生效"""
        h = _handler(exclude_genres="animation,16")
        ok, reason = h._hash_wash_allowed(
            {"media_type": "tv", "genres": [{"id": 16, "name": "Animation"}]},
            "tv",
            "番剧",
            "/x/a.mkv",
        )
        assert not ok and "排除" in reason
        assert h._hash_wash_allowed(
            {"media_type": "tv", "genres": [{"id": 18, "name": "Drama"}]},
            "tv",
            "国产剧",
            "/x/a.mkv",
        )[0]

    def test_exclude_anime_by_subcategory_and_path(self):
        h = _handler(exclude_genres="animation")
        assert not h._hash_wash_allowed(
            {"media_type": "tv", "sub_category": "日漫"}, "tv", "番", "/x/a.mkv"
        )[0]
        assert not h._hash_wash_allowed(
            {"media_type": "tv"}, "tv", "番", "/media/动漫/番/a.mkv"
        )[0]
        # exclude_genres 不含动漫类目时，路径含 /动漫/ 不应被误杀
        h2 = _handler(exclude_genres="horror")
        assert h2._hash_wash_allowed(
            {"media_type": "tv"}, "tv", "番", "/media/动漫/番/a.mkv"
        )[0]


class TestHashWasherCleanup:
    def test_cleanup_none_does_not_crash(self, tmp_path):
        washer = HashWasher({"enabled": True, "temp_dir": str(tmp_path)})
        washer.cleanup(None)  # 不应抛异常

    def test_stale_variants_recycled_but_active_kept(self, tmp_path):
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        source = src_dir / "Movie.2024.mkv"
        source.write_bytes(b"x" * 2048)
        temp_dir = tmp_path / "wash"
        temp_dir.mkdir()
        orphan = temp_dir / "Movie.2024.mkv"
        orphan.write_bytes(b"orphan")
        orphan_variant = temp_dir / "Movie.2024.1.mkv"
        orphan_variant.write_bytes(b"orphan1")
        active = temp_dir / "Movie.2024.2.mkv"
        active.write_bytes(b"active")
        unrelated = temp_dir / "Other.mkv"
        unrelated.write_bytes(b"keep")

        washer = HashWasher({"enabled": True, "temp_dir": str(temp_dir)})
        washer._active_temps.add(str(active))
        washer._cleanup_stale_variants(source)

        assert not orphan.exists()
        assert not orphan_variant.exists()
        assert active.exists(), "活跃副本不得被孤儿回收删除"
        assert unrelated.exists()
        assert source.exists()


class TestPickerWashTagOverride:
    def test_picker_wash_forces_wash_despite_whitelist_miss(self):
        h = _handler(only_languages="zh")
        ok, _ = h._hash_wash_allowed(
            {"original_language": "en", "media_type": "tv"},
            "tv",
            "Foreign",
            "/x/a.mkv",
            picker_tags={"picker", "picker-wash"},
        )
        assert ok

    def test_picker_nowash_forces_skip_despite_whitelist_hit(self):
        h = _handler(only_languages="zh")
        ok, reason = h._hash_wash_allowed(
            {"original_language": "zh", "media_type": "tv"},
            "tv",
            "国产剧",
            "/x/a.mkv",
            picker_tags={"picker", "picker-nowash"},
        )
        assert not ok and "picker-nowash" in reason
