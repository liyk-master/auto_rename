# -*- coding: utf-8 -*-
"""
emya 模型和服务单元测试
"""

import pytest
from datetime import datetime
from unittest.mock import Mock, patch, MagicMock

# 测试模型定义
class TestEmyaModels:
    """测试 emya 数据库模型"""

    def test_relation_type_constants(self):
        """测试关系类型常量"""
        from video_organizer.core.emya.models import RelationType

        assert RelationType.VIDEO_LIBRARY == "vb"
        assert RelationType.VIDEO_LIST == "vl"
        assert RelationType.VIDEO_SEASON == "vs"
        assert RelationType.VIDEO_EPISODE == "ve"

    def test_image_type_constants(self):
        """测试图片类型常量"""
        from video_organizer.core.emya.models import ImageType

        assert ImageType.PRIMARY == "Primary"
        assert ImageType.BACKDROP == "Backdrop"
        assert ImageType.THUMB == "Thumb"
        assert ImageType.LOGO == "Logo"

    def test_path_type_constants(self):
        """测试路径类型常量"""
        from video_organizer.core.emya.models import PathType

        assert PathType.TMDB == "tmdb"
        assert PathType.DOUBAN == "douban"
        assert PathType.URL == "url"
        assert PathType.LOCAL == "local"

    def test_video_type_constants(self):
        """测试视频类型常量"""
        from video_organizer.core.emya.models import VideoType

        assert VideoType.TV == "tv"
        assert VideoType.MOVIE == "movie"


class TestDatabaseManager:
    """测试数据库管理器"""

    def test_database_manager_class_exists(self):
        """测试 DatabaseManager 类存在"""
        from video_organizer.core.db_manager import DatabaseManager

        assert DatabaseManager is not None

    def test_init_db_function_exists(self):
        """测试 init_db 函数存在"""
        from video_organizer.core.db_manager import init_db

        assert callable(init_db)

    def test_get_db_function_exists(self):
        """测试 get_db 函数存在"""
        from video_organizer.core.db_manager import get_db

        assert callable(get_db)

    def test_session_scope_function_exists(self):
        """测试 session_scope 函数存在"""
        from video_organizer.core.db_manager import session_scope

        # session_scope 是一个生成器函数
        assert session_scope is not None


class TestEmyaService:
    """测试 emya 入库服务"""

    @patch("video_organizer.core.emya.service.get_db")
    def test_service_init(self, mock_get_db):
        """测试服务初始化"""
        from video_organizer.core.emya.service import EmyaService

        mock_db = MagicMock()
        mock_get_db.return_value = mock_db

        service = EmyaService(default_user_id=1)

        assert service.default_user_id == 1

    @patch("video_organizer.core.emya.service.get_db")
    def test_get_or_create_library(self, mock_get_db):
        """测试获取或创建媒体库"""
        from video_organizer.core.emya.service import EmyaService
        from video_organizer.core.emya.models import Library

        mock_db = MagicMock()
        mock_get_db.return_value = mock_db

        mock_session = MagicMock()
        mock_db.session_scope.return_value.__enter__ = Mock(return_value=mock_session)
        mock_db.session_scope.return_value.__exit__ = Mock(return_value=False)

        # 模拟媒体库不存在
        mock_session.query.return_value.filter.return_value.first.return_value = None

        service = EmyaService()

        # 由于需要实际数据库操作，这里只测试方法存在
        assert hasattr(service, "get_or_create_library")

    @patch("video_organizer.core.emya.service.get_db")
    def test_import_tv_show_structure(self, mock_get_db):
        """测试电视剧导入方法存在"""
        from video_organizer.core.emya.service import EmyaService

        mock_db = MagicMock()
        mock_get_db.return_value = mock_db

        service = EmyaService()

        # 验证方法存在
        assert hasattr(service, "import_tv_show")
        assert hasattr(service, "import_movie")
        assert hasattr(service, "import_from_metadata")

    @patch("video_organizer.core.emya.service.get_db")
    def test_search_video(self, mock_get_db):
        """测试搜索视频方法"""
        from video_organizer.core.emya.service import EmyaService

        mock_db = MagicMock()
        mock_get_db.return_value = mock_db

        service = EmyaService()

        # 验证方法存在
        assert hasattr(service, "search_video")
        assert hasattr(service, "get_video_detail")


class TestEmyaApiController:
    """测试 API 控制器"""

    def test_controller_class_exists(self):
        """测试控制器类存在"""
        from video_organizer.core.emya.api import EmyaApiController

        assert EmyaApiController is not None

    def test_init_controller_function_exists(self):
        """测试 init_controller 函数存在"""
        from video_organizer.core.emya.api import init_controller

        assert callable(init_controller)

    def test_get_controller_function_exists(self):
        """测试 get_controller 函数存在"""
        from video_organizer.core.emya.api import get_controller

        assert callable(get_controller)

    def test_quick_import_functions_exist(self):
        """测试快捷导入函数存在"""
        from video_organizer.core.emya.api import quick_import_tv, quick_import_movie

        assert callable(quick_import_tv)
        assert callable(quick_import_movie)

    def test_api_response_dataclass(self):
        """测试 API 响应数据类"""
        from video_organizer.core.emya.api import ApiResponse

        response = ApiResponse(
            success=True,
            message="操作成功",
            data={"id": 1},
        )

        assert response.success is True
        assert response.message == "操作成功"
        assert response.data == {"id": 1}
        assert response.error_code is None

    def test_import_tv_request_dataclass(self):
        """测试导入电视剧请求数据类"""
        from video_organizer.core.emya.api import ImportTVRequest

        request = ImportTVRequest(
            tmdb_id=12345,
            title="测试剧集",
            library_id=1,
        )

        assert request.tmdb_id == 12345
        assert request.title == "测试剧集"
        assert request.library_id == 1
        assert request.seasons == []

    def test_import_movie_request_dataclass(self):
        """测试导入电影请求数据类"""
        from video_organizer.core.emya.api import ImportMovieRequest

        request = ImportMovieRequest(
            tmdb_id=67890,
            title="测试电影",
            library_id=2,
            runtime=120,
        )

        assert request.tmdb_id == 67890
        assert request.title == "测试电影"
        assert request.library_id == 2
        assert request.runtime == 120
        assert request.media_files == []


class TestConfigIntegration:
    """测试配置集成"""

    def test_emya_db_config_in_default_config(self):
        """测试默认配置中包含 emya_db 配置"""
        from video_organizer.core.config_loader import DEFAULT_CONFIG

        assert "emya_db" in DEFAULT_CONFIG
        assert "enabled" in DEFAULT_CONFIG["emya_db"]
        assert "host" in DEFAULT_CONFIG["emya_db"]
        assert "port" in DEFAULT_CONFIG["emya_db"]
        assert "database" in DEFAULT_CONFIG["emya_db"]

    def test_emya_db_config_defaults(self):
        """测试 emya_db 默认配置值"""
        from video_organizer.core.config_loader import DEFAULT_CONFIG

        emya_config = DEFAULT_CONFIG["emya_db"]

        assert emya_config["enabled"] is False
        assert emya_config["host"] == "localhost"
        assert emya_config["port"] == 3306
        assert emya_config["user"] == "root"
        assert emya_config["database"] == "emya"
        assert emya_config["default_user_id"] == 1
        assert emya_config["default_tv_library"] == "电视剧"
        assert emya_config["default_movie_library"] == "电影"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


class TestEmyaHashNormalize:
    """测试 content_hash 规范化与删除查找辅助函数"""

    def test_normalize_32hex_gets_md5_prefix(self):
        """32 位十六进制应规范化为 md5: 前缀（不再产生 sha256:<32hex> 畸形格式）"""
        from video_organizer.core.emya.service import EmyaService

        assert EmyaService._normalize_content_hash(
            "5f2dd1b3c01a98a99cd5bd1b7ff58dab"
        ) == "md5:5f2dd1b3c01a98a99cd5bd1b7ff58dab"

    def test_normalize_64hex_gets_sha256_prefix(self):
        """64 位十六进制应规范化为 sha256: 前缀"""
        from video_organizer.core.emya.service import EmyaService

        h = "5fe5346f8ffa274cdfc3db726d2d149640baa429" + "0" * 24
        assert len(h) == 64
        assert EmyaService._normalize_content_hash(h) == f"sha256:{h}"

    def test_normalize_uppercase_lowercases(self):
        """大写哈希应统一转小写存储"""
        from video_organizer.core.emya.service import EmyaService

        assert EmyaService._normalize_content_hash(
            "5F2DD1B3C01A98A99CD5BD1B7FF58DAB"
        ) == "md5:5f2dd1b3c01a98a99cd5bd1b7ff58dab"

    def test_normalize_preserves_existing_valid_prefix(self):
        """已带正确前缀且长度为 64 的值原样保留（去重）"""
        from video_organizer.core.emya.service import EmyaService

        h = "5fe5346f8ffa274cdfc3db726d2d149640baa429" + "0" * 24
        assert EmyaService._normalize_content_hash(f"sha256:{h}") == f"sha256:{h}"

    def test_normalize_legacy_sha256_32hex_fixed(self):
        """历史畸形 sha256:<32hex> 应被纠正为 md5:<32hex>"""
        from video_organizer.core.emya.service import EmyaService

        assert EmyaService._normalize_content_hash(
            "sha256:5f2dd1b3c01a98a99cd5bd1b7ff58dab"
        ) == "md5:5f2dd1b3c01a98a99cd5bd1b7ff58dab"

    def test_like_escape(self):
        """LIKE 通配符应被转义，避免文件名中的 %/_ 干扰"""
        from video_organizer.core.emya.service import EmyaService

        assert EmyaService._like_escape("a%b_c") == r"a\%b\_c"

    def test_query_media_by_hash_candidates(self):
        """哈希查询候选应覆盖裸值 / sha256: / md5: / sha1: 四种前缀"""
        from video_organizer.core.emya.service import EmyaService

        service = EmyaService.__new__(EmyaService)
        mock_session = MagicMock()
        mock_query = MagicMock()
        mock_session.query.return_value = mock_query
        mock_query.filter.return_value = mock_query
        mock_query.order_by.return_value = mock_query
        mock_query.all.return_value = []

        service._query_media_by_hash(mock_session, "5f2dd1b3c01a98a99cd5bd1b7ff58dab")
        # 校验传给 filter 的候选集合
        call_args = mock_query.filter.call_args
        assert call_args is not None
        in_expr = call_args[0][0]
        assert set(in_expr.right.value) == {
            "5f2dd1b3c01a98a99cd5bd1b7ff58dab",
            "sha256:5f2dd1b3c01a98a99cd5bd1b7ff58dab",
            "md5:5f2dd1b3c01a98a99cd5bd1b7ff58dab",
            "sha1:5f2dd1b3c01a98a99cd5bd1b7ff58dab",
        }


class TestMediaDedupeSelfHeal:
    """content_hash 冲突自愈：区分「真重复」与「孤儿残留」

    背景：video_media.content_hash 上是**全局唯一**索引，历史孤儿行（父级
    video_list 已被裸删）会永久占用哈希，使同一个文件再也插不进来，而异常被
    当成「媒体已存在」吞掉。这里锁两个目标：
      1. 快路径（无冲突）零额外查询 —— 保住「INSERT 优先」的性能设计；
      2. 只有「冲突行父级已消失」才清理重试，真重复一律跳过，绝不无限重试。
    """

    @staticmethod
    def _service():
        from video_organizer.core.emya.service import EmyaService

        return EmyaService.__new__(EmyaService)

    @staticmethod
    def _fake_media(list_id=1, season_id=2, episode_id=3):
        from unittest.mock import MagicMock

        m = MagicMock()
        m.id = 999
        m.video_list_id = list_id
        m.video_season_id = season_id
        m.video_episode_id = episode_id
        m.content_hash = "sha256:" + "a" * 64
        return m

    def test_happy_path_makes_no_extra_queries(self):
        """哈希不重复：只调用一次 create_media，不查冲突、不清理"""
        service = self._service()
        sentinel = self._fake_media()

        with patch.object(service, "create_media", return_value=sentinel) as create_media, \
             patch.object(service, "_find_media_by_content_hash") as find_conflict, \
             patch.object(service, "purge_orphan_media") as purge:
            result = service.create_media_healing(
                session=MagicMock(), content_hash="sha256:" + "a" * 64, path_url="x"
            )

        assert result is sentinel
        assert create_media.call_count == 1
        find_conflict.assert_not_called()
        purge.assert_not_called()

    def test_healthy_conflict_is_skipped_without_insert(self):
        """批量预分类已知是健康重复：连失败的 INSERT 都省掉，直接跳过"""
        service = self._service()
        conflict = self._fake_media()

        with patch.object(service, "create_media") as create_media, \
             patch.object(service, "_media_missing_parents", return_value=[]), \
             patch.object(service, "purge_orphan_media") as purge:
            result = service.create_media_healing(
                session=MagicMock(),
                content_hash="sha256:" + "a" * 64,
                known_conflict=conflict,
                path_url="x",
            )

        assert result is None
        create_media.assert_not_called()
        purge.assert_not_called()

    def test_known_orphan_conflict_purges_then_inserts(self):
        """批量预分类命中孤儿残留：先清残留，再正常插入"""
        service = self._service()
        conflict = self._fake_media()
        new_row = self._fake_media()

        with patch.object(service, "create_media", return_value=new_row) as create_media, \
             patch.object(service, "_media_missing_parents", return_value=["video_list"]), \
             patch.object(service, "purge_orphan_media", return_value=True) as purge:
            result = service.create_media_healing(
                session=MagicMock(),
                content_hash="sha256:" + "a" * 64,
                known_conflict=conflict,
                path_url="x",
            )

        assert result is new_row
        assert purge.call_count == 1
        assert purge.call_args[0][1] is conflict
        assert create_media.call_count == 1

    def test_conflict_orphan_heals_and_retries(self):
        """未预分类、撞键后发现是孤儿：清理后重试一次并成功"""
        from sqlalchemy.exc import IntegrityError

        service = self._service()
        conflict = self._fake_media()
        new_row = self._fake_media()

        with patch.object(
            service, "create_media", side_effect=[IntegrityError("i", {}, Exception("dup")), new_row]
        ) as create_media, \
             patch.object(service, "_find_media_by_content_hash", return_value=conflict), \
             patch.object(service, "_media_missing_parents", return_value=["video_list"]), \
             patch.object(service, "purge_orphan_media", return_value=True) as purge:
            result = service.create_media_healing(
                session=MagicMock(), content_hash="sha256:" + "a" * 64, path_url="x"
            )

        assert result is new_row
        assert create_media.call_count == 2
        assert purge.call_count == 1

    def test_conflict_healthy_skips_after_one_attempt(self):
        """撞键后父级健康：视为真重复，跳过，不清理不重试"""
        from sqlalchemy.exc import IntegrityError

        service = self._service()
        conflict = self._fake_media()

        with patch.object(
            service, "create_media", side_effect=IntegrityError("i", {}, Exception("dup"))
        ) as create_media, \
             patch.object(service, "_find_media_by_content_hash", return_value=conflict), \
             patch.object(service, "_media_missing_parents", return_value=[]), \
             patch.object(service, "purge_orphan_media") as purge:
            result = service.create_media_healing(
                session=MagicMock(), content_hash="sha256:" + "a" * 64, path_url="x"
            )

        assert result is None
        assert create_media.call_count == 1
        purge.assert_not_called()

    def test_retry_still_conflicting_gives_up(self):
        """清理后重试仍撞键（并发竞争）：返回 None，不无限重试"""
        from sqlalchemy.exc import IntegrityError

        service = self._service()
        conflict = self._fake_media()
        dup = IntegrityError("i", {}, Exception("dup"))

        with patch.object(service, "create_media", side_effect=[dup, dup]) as create_media, \
             patch.object(service, "_find_media_by_content_hash", return_value=conflict), \
             patch.object(service, "_media_missing_parents", return_value=["video_list"]), \
             patch.object(service, "purge_orphan_media", return_value=True):
            result = service.create_media_healing(
                session=MagicMock(), content_hash="sha256:" + "a" * 64, path_url="x"
            )

        assert result is None
        assert create_media.call_count == 2

    def test_non_hash_integrity_error_propagates(self):
        """没有 content_hash 的 IntegrityError（其他唯一约束）必须原样抛出"""
        from sqlalchemy.exc import IntegrityError

        service = self._service()
        dup = IntegrityError("i", {}, Exception("dup"))

        with patch.object(service, "create_media", side_effect=dup):
            with pytest.raises(IntegrityError):
                service.create_media_healing(session=MagicMock(), path_url="x")

    def test_missing_parents_single_query(self):
        """父级存在性检查只发 1 条 SQL；全健康返回空列表"""
        service = self._service()
        session = MagicMock()
        session.execute.return_value.first.return_value = (1, 1, 1)

        assert service._media_missing_parents(session, self._fake_media()) == []
        assert session.execute.call_count == 1

    def test_missing_parents_reports_gone(self):
        """父级列表已消失时能报出来"""
        service = self._service()
        session = MagicMock()
        session.execute.return_value.first.return_value = (0, 1, 1)

        assert service._media_missing_parents(session, self._fake_media()) == ["video_list"]

    def test_missing_parents_ignores_null_columns(self):
        """电影类媒体没有 season/episode 时，不应被误判为孤儿"""
        service = self._service()
        session = MagicMock()
        session.execute.return_value.first.return_value = (1, 0, 0)

        media = self._fake_media(season_id=None, episode_id=None)
        assert service._media_missing_parents(session, media) == []

    def test_classify_content_hashes_batches(self):
        """批量预分类：一次查询映射 原始 hash → 已存在行，正常化键也能命中"""
        service = self._service()
        raw = "b" * 64
        existing = self._fake_media()
        existing.content_hash = f"sha256:{raw}"

        session = MagicMock()
        query = MagicMock()
        session.query.return_value = query
        query.filter.return_value = query
        query.all.return_value = [existing]

        result = service.classify_content_hashes(session, [raw, "c" * 64, None])

        assert result[raw] is existing
        assert result["c" * 64] is None
        assert None not in result
        assert session.query.call_count == 1


class TestEmyaPeoples:
    """演职人员写入：role/type/original_name 与合并语义

    背景（现网核实）：
      * video_list.peoples 44,981 行全被写成 JSON **STRING**（`json.dumps` 赋给 JSON 列），
        emya 的 `JSON_CONTAINS(peoples, '{"id":..}')` 匹配不到 → 按人物筛选失效；
      * video_people.type 全表为空，emby 端 `formatPeople` 读这一列；
      * `original_name` 不写，emby 端也读它；
      * `if not video_list.peoples` 才写 → 已有条目永不刷新；
      * upsert 撞唯一键 `session.rollback()` 会把同事务里的 video_list/海报一起回滚。
    """

    @staticmethod
    def _service():
        from video_organizer.core.emya.service import EmyaService

        return EmyaService.__new__(EmyaService)

    # ---------- upsert_people ----------

    def test_upsert_people_writes_type_and_original_name(self):
        from video_organizer.core.emya.models import VideoPeople  # noqa: F401

        svc = self._service()
        session = MagicMock()
        session.query.return_value.filter.return_value.first.return_value = None

        svc.upsert_people(
            session,
            tmdb_id="12345",
            name="张三",
            original_name="Zhang San",
            people_type="Actor",
        )

        # 真实 session 才会在 flush 时回填 id，这里检查落库对象本身
        added = session.add.call_args[0][0]
        assert isinstance(added, VideoPeople)
        assert added.tmdb_id == 12345
        assert added.type == "Actor"
        assert added.original_name == "Zhang San"
        assert added.name_en == "Zhang San"

    def test_upsert_people_skips_invalid_tmdb_id(self):
        svc = self._service()
        session = MagicMock()

        assert svc.upsert_people(session, tmdb_id="", name="x") is None
        assert svc.upsert_people(session, tmdb_id=None, name="x") is None
        session.query.assert_not_called()

    def test_upsert_people_fills_missing_type_on_existing(self):
        svc = self._service()
        existing = MagicMock()
        existing.id = 7
        existing.type = ""
        existing.original_name = None
        session = MagicMock()
        session.query.return_value.filter.return_value.first.return_value = existing

        assert svc.upsert_people(session, "99", "n", original_name="N", people_type="Director") == 7
        assert existing.type == "Director"
        assert existing.original_name == "N"
        session.flush.assert_called()

    def test_upsert_people_does_not_overwrite_existing_type(self):
        svc = self._service()
        existing = MagicMock()
        existing.id = 8
        existing.type = "Actor"
        session = MagicMock()
        session.query.return_value.filter.return_value.first.return_value = existing

        svc.upsert_people(session, "99", "n", people_type="Director")
        assert existing.type == "Actor"

    def test_upsert_people_uses_savepoint_not_full_rollback(self):
        """撞唯一键时只回滚 savepoint，不能把外层事务一起回滚"""
        from sqlalchemy.exc import IntegrityError

        svc = self._service()
        session = MagicMock()
        existing = MagicMock()
        existing.id = 5
        # 第一次查询（预先查重）没有；INSERT 撞键后第二次查询能查到
        session.query.return_value.filter.return_value.first.side_effect = [None, existing]
        session.flush.side_effect = IntegrityError("i", {}, Exception("dup"))

        assert svc.upsert_people(session, "77", "n", people_type="Actor") == 5
        session.begin_nested.assert_called_once()
        session.rollback.assert_not_called()

    # ---------- _peoples_from_credits ----------

    def test_peoples_from_credits_builds_role_and_type(self):
        svc = self._service()
        session = MagicMock()

        with patch.object(svc, "upsert_people", side_effect=[101, 102, 103]) as upsert:
            entries = svc._peoples_from_credits(
                session,
                cast=[
                    {"id": 1, "name": "A", "character": "Alice"},
                    {"id": 2, "name": "B", "character": "Bob"},
                ],
                crew=[
                    {"id": 3, "name": "C", "job": "Director"},
                    {"id": 4, "name": "D", "job": "Catering"},   # 职务不在白名单
                ],
            )

        assert entries == [
            {"id": 101, "role": "Alice", "type": "Actor"},
            {"id": 102, "role": "Bob", "type": "Actor"},
            {"id": 103, "role": "", "type": "Director"},
        ]
        assert upsert.call_count == 3
        assert upsert.call_args_list[0].kwargs["people_type"] == "Actor"
        assert upsert.call_args_list[2].kwargs["people_type"] == "Director"

    def test_peoples_from_credits_caps_cast(self):
        svc = self._service()
        session = MagicMock()
        cast = [{"id": i, "name": f"n{i}", "character": c} for i, c in enumerate("abcdefghijklmnopqrst")]
        with patch.object(svc, "upsert_people", side_effect=range(1, 100)):
            entries = svc._peoples_from_credits(session, cast=cast, crew=[], max_cast=15)
        assert len(entries) == 15

    def test_peoples_from_credits_ignores_items_without_tmdb_id(self):
        """renamer 历史缓存里可能没有 id，不能写坏数据"""
        svc = self._service()
        session = MagicMock()
        with patch.object(svc, "upsert_people", return_value=None) as upsert:
            entries = svc._peoples_from_credits(
                session, cast=[{"name": "no-id"}], crew=[{"name": "n", "job": "Director"}]
            )
        assert entries == []
        assert upsert.call_count == 1  # 无 id 的 crew 直接跳过，不进 upsert

    # ---------- _merge_peoples ----------

    def test_merge_peoples_writes_real_list_not_string(self):
        """新写入必须是 JSON 数组，不能再存成 string"""
        svc = self._service()
        session = MagicMock()
        video_list = MagicMock()
        video_list.peoples = None

        changed = svc._merge_peoples(
            session, video_list, [{"id": 1, "role": "Alice", "type": "Actor"}]
        )

        assert changed is True
        assert isinstance(video_list.peoples, list)
        assert video_list.peoples[0]["role"] == "Alice"
        session.flush.assert_called()

    def test_merge_peoples_parses_legacy_string(self):
        """历史 string 格式要能读出来并升级成数组"""
        import json

        svc = self._service()
        session = MagicMock()
        video_list = MagicMock()
        video_list.peoples = json.dumps([{"id": 1, "role": "Old", "type": "Actor"}])

        svc._merge_peoples(
            session, video_list, [{"id": 2, "role": "New", "type": "Actor"}]
        )

        assert isinstance(video_list.peoples, list)
        assert {p["id"] for p in video_list.peoples} == {1, 2}
        assert video_list.peoples[0]["role"] == "Old"

    def test_merge_peoples_updates_role_and_type(self):
        """改季集/重识别后角色名变化要刷新（旧实现 if not peoples 永不更新）"""
        svc = self._service()
        session = MagicMock()
        video_list = MagicMock()
        video_list.peoples = [{"id": 1, "role": "", "type": "Actor"}]

        changed = svc._merge_peoples(
            session, video_list, [{"id": 1, "role": "Alice", "type": "Actor"}]
        )

        assert changed is True
        assert video_list.peoples == [{"id": 1, "role": "Alice", "type": "Actor"}]

    def test_merge_peoples_no_change_does_not_flush(self):
        svc = self._service()
        session = MagicMock()
        video_list = MagicMock()
        video_list.peoples = [{"id": 1, "role": "Alice", "type": "Actor"}]

        changed = svc._merge_peoples(
            session, video_list, [{"id": 1, "role": "Alice", "type": "Actor"}]
        )

        assert changed is False
        session.flush.assert_not_called()

    def test_merge_peoples_ignores_garbage(self):
        svc = self._service()
        session = MagicMock()
        video_list = MagicMock()
        video_list.peoples = "not-json"

        assert svc._merge_peoples(session, video_list, []) is False
        assert svc._merge_peoples(session, video_list, [{"id": 2}]) is True
        assert video_list.peoples == [{"id": 2}]

    # ---------- _apply_peoples_from_tmdb_data ----------

    def test_apply_peoples_handles_cast_crew_keys(self):
        """import_from_metadata 只传 cast/crew（不是 peoples）也要能写入"""
        svc = self._service()
        session = MagicMock()
        video_list = MagicMock()
        video_list.peoples = None

        with patch.object(svc, "_peoples_from_credits", return_value=[{"id": 9, "role": "X", "type": "Actor"}]):
            svc._apply_peoples_from_tmdb_data(
                session,
                video_list,
                {"cast": [{"id": 1, "name": "A", "character": "X"}], "crew": []},
            )

        assert video_list.peoples == [{"id": 9, "role": "X", "type": "Actor"}]

    def test_apply_peoples_merges_existing_people_list(self):
        svc = self._service()
        session = MagicMock()
        video_list = MagicMock()
        video_list.peoples = [{"id": 1, "role": "Old", "type": "Actor"}]

        with patch.object(svc, "_peoples_from_credits", return_value=[]):
            svc._apply_peoples_from_tmdb_data(
                session, video_list, {"peoples": [{"id": 1, "role": "New", "type": "Actor"}]}
            )

        assert video_list.peoples == [{"id": 1, "role": "New", "type": "Actor"}]


class TestRenamerCastIds:
    """renamer 产出的 cast/crew 必须带 TMDB 人物 id，否则 emya 无法 upsert"""

    def test_cast_entries_include_tmdb_id(self):
        import inspect
        from video_organizer.core.renamer import renamer as mod

        src = inspect.getsource(mod)
        # 4 处 cast/crew 构建都必须带 id
        assert src.count('"id": actor.get("id")') >= 4
        assert src.count('"id": crew.get("id")') >= 2
        assert src.count('"id": memb.get("id")') >= 1
