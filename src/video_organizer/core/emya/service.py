# -*- coding: utf-8 -*-
"""
emya 入库服务

提供视频元数据入库到 emya 数据库的核心逻辑
支持电视剧和电影的完整入库流程
"""

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Dict, List, Any, Tuple, Iterable
from urllib.parse import quote

from sqlalchemy.orm import Session
from sqlalchemy import and_, or_, text
from sqlalchemy.exc import IntegrityError

from .models import (
    Library,
    VideoList,
    VideoSeason,
    VideoEpisode,
    VideoMedia,
    VideoSubtitle,
    VideoImage,
    VideoListTitleAlias,
    VideoGenre,
    VideoTag,
    VideoCollection,
    VideoCollectionItem,
    VideoRating,
    VideoPeople,
    UserVideoRecord,
    RelationType,
    ImageType,
    PathType,
    VideoType,
)
from ..db_manager import get_db

logger = logging.getLogger(__name__)

# 批量入库时，命中数 ≥ 该值就先跑一次「哈希预分类」（1 条 SQL），
# 换掉 N 次「撞唯一键的失败 INSERT」（实测单次失败 INSERT 中位 1.2ms、均值 9ms）。
# 少于这个量时，逐行「先插再算了」更快。
MEDIA_BATCH_PRECHECK = 5


class EmyaService:
    """emya 入库服务"""

    # 年可省略：renamer 在年份未知时会生成不带 (Year) 的目录名，
    # 如 ``Title {tmdbid=123}``；仍然必须带 {tmdbid=...}。
    _FOLDER_REGEX = re.compile(r'^(.+?)(?: \((\d{4})\))? \{tmdbid=(\d+)\}$')

    def __init__(self, default_user_id: Optional[int] = None):
        """
        初始化服务

        Args:
            default_user_id: 默认用户ID（用于上传者标识）
        """
        self.db = get_db()
        self.default_user_id = default_user_id

    def _is_valid_date(self, date_str: str) -> bool:
        """
        检查日期字符串是否为有效的日期格式

        Args:
            date_str: 日期字符串

        Returns:
            是否有效
        """
        import re
        # 支持 YYYY-MM-DD 或 YYYY-MM-DD 格式
        pattern = r'^\d{4}-\d{2}-\d{2}$'
        if re.match(pattern, date_str):
            try:
                from datetime import datetime

                datetime.strptime(date_str, '%Y-%m-%d')
                return True
            except ValueError:
                return False
        return False

    # ============================================================
    # 媒体库操作
    # ============================================================

    def get_or_create_library(
        self,
        session: Session,
        name: str,
        role: str = "public",
    ) -> Library:
        """
        获取或创建媒体库

        Args:
            session: 数据库会话
            name: 媒体库名称（如"国产剧"、"外语电影"）
            role: 角色权限，默认 "public"

        Returns:
            Library 实例
        """
        library = session.query(Library).filter(
            and_(Library.name == name, Library.deleted_at.is_(None))
        ).first()

        if library is None:
            library = Library(
                name=name,
                role=role,
            )
            session.add(library)
            session.flush()
            logger.info(f"创建媒体库: {name} (ID: {library.id})")
        else:
            logger.debug(f"媒体库已存在: {name} (ID: {library.id})")

        return library

    def get_library_by_id(self, session: Session, library_id: int) -> Optional[Library]:
        """根据ID获取媒体库"""
        return session.query(Library).filter(
            and_(Library.id == library_id, Library.deleted_at.is_(None))
        ).first()

    # ============================================================
    # 视频列表操作
    # ============================================================

    def get_video_by_tmdb_id(
        self, session: Session, tmdb_id: int, video_type: str
    ) -> Optional[VideoList]:
        """
        根据 TMDB ID 获取视频

        Args:
            session: 数据库会话
            tmdb_id: TMDB ID
            video_type: 视频类型 (tv/movie)

        Returns:
            VideoList 实例或 None
        """
        return session.query(VideoList).filter(
            and_(
                VideoList.tmdb_id == tmdb_id,
                VideoList.video_type == video_type,
                VideoList.deleted_at.is_(None),
            )
        ).first()

    def create_video_list(
        self,
        session: Session,
        video_library_id: Optional[int],
        video_type: str,
        title: str,
        origin_title: Optional[str] = None,
        description: Optional[str] = None,
        date_air: Optional[str] = None,
        runtime: Optional[int] = None,
        tmdb_id: Optional[str] = None,
        tagline: Optional[str] = None,
        genres: Optional[List[Dict]] = None,
        peoples: Optional[List[Dict]] = None,
        upcoming: Optional[str] = None,
        remark: Optional[str] = None,
    ) -> VideoList:
        """
        创建视频列表

        Args:
            session: 数据库会话
            video_library_id: 媒体库ID
            video_type: 类型 (tv/movie)
            title: 标题
            origin_title: 原始标题
            description: 简介
            date_air: 上映日期
            runtime: 时长(分钟)
            tmdb_id: TMDB ID
            tagline: 标语
            genres: 类型列表
            peoples: 人物列表
            upcoming: 即将上映
            remark: 备注

        Returns:
            VideoList 实例
        """
        # 处理日期格式：确保是有效的日期格式
        if date_air:
            # 如果只是年份（4位数字），转换为 YYYY-01-01
            if isinstance(date_air, str) and len(date_air) == 4 and date_air.isdigit():
                date_air = f"{date_air}-01-01"
            # 如果日期格式不正确，设为 None
            elif isinstance(date_air, str) and not self._is_valid_date(date_air):
                logger.warning(f"无效的日期格式: {date_air}，将设为 None")
                date_air = None

        try:
            video_list = VideoList(
                video_library_id=video_library_id,
                video_type=video_type,
                title=title,
                origin_title=origin_title,
                description=description,
                date_air=date_air,
                runtime=runtime,
                tmdb_id=tmdb_id,
                tagline=tagline,
                genres=genres,
                peoples=peoples,
                upcoming=upcoming,
                remark=remark,
            )
            session.add(video_list)
            session.flush()
            logger.info(f"创建视频: {title} (ID: {video_list.id}, TMDB: {tmdb_id})")
            return video_list
        except IntegrityError:
            session.rollback()
            existing = self.get_video_by_tmdb_id(session, tmdb_id, video_type)
            if existing:
                logger.warning(
                    f"视频已存在，返回已有记录: {title} (TMDB: {tmdb_id})"
                )
                return existing
            raise

    def update_video_list(
        self, session: Session, video_list: VideoList, **kwargs
    ) -> VideoList:
        """
        更新视频列表

        Args:
            session: 数据库会话
            video_list: VideoList 实例
            **kwargs: 要更新的字段

        Returns:
            更新后的 VideoList 实例
        """
        for key, value in kwargs.items():
            if hasattr(video_list, key) and value is not None:
                setattr(video_list, key, value)
        session.flush()
        logger.debug(f"更新视频: {video_list.title} (ID: {video_list.id})")
        return video_list

    def add_title_alias(
        self,
        session: Session,
        video_list_id: int,
        title: str,
        language: Optional[str] = None,
    ) -> VideoListTitleAlias:
        """
        添加标题别名

        Args:
            session: 数据库会话
            video_list_id: 视频ID
            title: 别名
            language: 语言

        Returns:
            VideoListTitleAlias 实例
        """
        # 检查是否已存在
        existing = session.query(VideoListTitleAlias).filter(
            and_(
                VideoListTitleAlias.video_list_id == video_list_id,
                VideoListTitleAlias.title == title,
                VideoListTitleAlias.deleted_at.is_(None),
            )
        ).first()

        if existing:
            return existing

        alias = VideoListTitleAlias(
            video_list_id=video_list_id,
            title=title,
            language=language,
        )
        session.add(alias)
        session.flush()
        return alias

    def _touch_video_list_updated_at(self, session: Session, video_list_id: int) -> None:
        session.query(VideoList).filter(VideoList.id == video_list_id).update(
            {"updated_at": datetime.now(timezone.utc).replace(tzinfo=None)}
        )

    # ============================================================
    # 季操作
    # ============================================================

    def get_season(
        self, session: Session, video_list_id: int, season_number: int
    ) -> Optional[VideoSeason]:
        """获取指定季"""
        return session.query(VideoSeason).filter(
            and_(
                VideoSeason.video_list_id == video_list_id,
                VideoSeason.season_number == season_number,
                VideoSeason.deleted_at.is_(None),
            )
        ).first()

    def create_season(
        self,
        session: Session,
        video_list_id: int,
        season_number: int,
        title: Optional[str] = None,
        description: Optional[str] = None,
        date_air: Optional[str] = None,
        season_number_custom: Optional[int] = None,
    ) -> VideoSeason:
        """
        创建电视季

        Args:
            session: 数据库会话
            video_list_id: 视频ID
            season_number: 季数
            title: 标题
            description: 简介
            date_air: 上映日期
            season_number_custom: 自定义季数

        Returns:
            VideoSeason 实例
        """
        # 确保 season_number 是整数
        try:
            season_number = int(season_number) if season_number is not None else 1
        except (ValueError, TypeError):
            season_number = 1

        try:
            season = VideoSeason(
                video_list_id=video_list_id,
                season_number=season_number,
                title=title or f"第{season_number}季",
                description=description,
                date_air=date_air,
                season_number_custom=season_number_custom,
            )
            session.add(season)
            session.flush()
            logger.info(
                f"创建季: S{season_number:02d} (ID: {season.id}, Video: {video_list_id})"
            )
            return season
        except IntegrityError:
            session.rollback()
            existing = self.get_season(session, video_list_id, season_number)
            if existing:
                logger.warning(
                    f"季已存在，返回已有记录: S{season_number:02d} (Video: {video_list_id})"
                )
                return existing
            raise

    # ============================================================
    # 集操作
    # ============================================================

    def get_episode(
        self, session: Session, video_season_id: int, episode_number: int
    ) -> Optional[VideoEpisode]:
        """获取指定集"""
        return session.query(VideoEpisode).filter(
            and_(
                VideoEpisode.video_season_id == video_season_id,
                VideoEpisode.episode_number == episode_number,
                VideoEpisode.deleted_at.is_(None),
            )
        ).first()

    def create_episode(
        self,
        session: Session,
        video_list_id: int,
        video_season_id: int,
        episode_number: int,
        title: Optional[str] = None,
        description: Optional[str] = None,
        date_air: Optional[str] = None,
        runtime: Optional[int] = None,
        poster: Optional[str] = None,
        still: Optional[str] = None,
        tmdb_id: Optional[int] = None,
        imdb_id: Optional[str] = None,
    ) -> VideoEpisode:
        """
        创建电视集

        Args:
            session: 数据库会话
            video_list_id: 视频ID
            video_season_id: 季ID
            episode_number: 集数
            title: 标题
            description: 简介
            date_air: 上映日期
            runtime: 时长(分钟)
            poster: 海报路径
            still: 剧照路径
            tmdb_id: TMDB ID
            imdb_id: IMDB ID

        Returns:
            VideoEpisode 实例
        """
        # 确保 episode_number 是整数
        try:
            episode_number = int(episode_number) if episode_number is not None else 1
        except (ValueError, TypeError):
            episode_number = 1

        try:
            episode = VideoEpisode(
                video_list_id=video_list_id,
                video_season_id=video_season_id,
                episode_number=episode_number,
                title=title or f"第{episode_number}集",
                description=description,
                date_air=date_air,
                runtime=runtime,
                poster=poster,
                still=still,
                tmdb_id=tmdb_id,
                imdb_id=imdb_id,
            )
            session.add(episode)
            session.flush()
            self._touch_video_list_updated_at(session, video_list_id)
            logger.info(
                f"创建集: E{episode_number:02d} (ID: {episode.id}, Season: {video_season_id})"
            )
            return episode
        except IntegrityError:
            session.rollback()
            existing = self.get_episode(session, video_season_id, episode_number)
            if existing:
                logger.warning(
                    f"集已存在，返回已有记录: E{episode_number:02d} (Season: {video_season_id})"
                )
                return existing
            raise

    # ============================================================
    # 媒体资源操作
    # ============================================================

    @staticmethod
    def _normalize_content_hash(value: Optional[str]) -> Optional[str]:
        """规范化 content_hash：剥掉已有前缀、统一小写、按长度补正确前缀。

        32 位十六进制 → md5:；64 位十六进制 → sha256:；其他格式原样返回。
        避免再产生 `sha256:<32位hex>` 这类畸形格式导致删除链匹配失败
        （历史数据中此类畸形行正是“删一部剧残留几集”的根因之一）。
        """
        if not value:
            return value
        v = value.strip()
        for p in ("sha256:", "md5:", "sha1:"):
            if v.lower().startswith(p):
                v = v[len(p):]
        v = v.lower()
        if re.fullmatch(r"[0-9a-f]{32}", v):
            return f"md5:{v}"
        if re.fullmatch(r"[0-9a-f]{64}", v):
            return f"sha256:{v}"
        return value

    def create_media(
        self,
        session: Session,
        name: str,
        path_url: str,
        path_type: str = PathType.URL,
        video_list_id: Optional[int] = None,
        video_season_id: Optional[int] = None,
        video_episode_id: Optional[int] = None,
        user_id: Optional[int] = None,
        status: str = "active",
        file_size: Optional[int] = None,
        file_second: Optional[int] = None,
        file_container: Optional[str] = None,
        file_resolution: Optional[str] = None,
        file_matadata: Optional[dict] = None,
        file_chapters: Optional[dict] = None,
        number_view: Optional[int] = 0,
        content_hash: Optional[str] = None,
        source: str = "139",
    ) -> VideoMedia:
        """
        创建媒体资源（直接写入 + content_hash 唯一约束去重）。

        不再先查询再写入：直接 INSERT，content_hash 冲突（IntegrityError）时
        回滚本次插入并返回已存在的记录，省去一次慢查询。

        Args:
            ...: （同前）
            content_hash: 文件 SHA256 hash。提供时走直接写入+去重；不提供时退化为原逻辑。

        Returns:
            VideoMedia 实例（可能是已存在的记录）
        """
        if content_hash:
            content_hash = self._normalize_content_hash(content_hash)
        media = VideoMedia(
            uuid=str(uuid.uuid4()),
            video_list_id=video_list_id,
            video_season_id=video_season_id,
            video_episode_id=video_episode_id,
            user_id=user_id or self.default_user_id,
            name=name,
            status=status,
            file_size=file_size,
            file_second=file_second,
            file_container=file_container,
            file_resolution=file_resolution,
            file_matadata=file_matadata,
            file_chapters=file_chapters,
            path_type=path_type,
            path_url=path_url,
            number_view=number_view,
            content_hash=content_hash,
            source=source,
        )
        savepoint = session.begin_nested()
        try:
            session.add(media)
            session.flush()
        except IntegrityError:
            # content_hash 唯一约束冲突 → 回滚本次插入，由调用方自行处理（通常跳过）
            savepoint.rollback()
            raise
        finally:
            try:
                savepoint.commit()
            except Exception:
                pass
        self._touch_video_list_updated_at(session, video_list_id)
        logger.info(f"创建媒体资源: {name} (ID: {media.id})")
        return media

    # 父级列名 → ORM 模型，用于判断一条 media 是不是孤儿残留
    _MEDIA_PARENT_MODELS: Tuple[Tuple[str, str, Any], ...] = (
        ("video_list_id", "video_list", VideoList),
        ("video_season_id", "video_season", VideoSeason),
        ("video_episode_id", "video_episode", VideoEpisode),
    )

    def _media_missing_parents(self, session: Session, media: VideoMedia) -> List[str]:
        """返回该媒体行**已经消失**的父级名称列表（空列表 = 父级健康）。

        只发 **1 条 SQL**（三个 ``EXISTS`` 子查询合并），因为这是重复入库路径上
        唯一的额外开销：实测 3 条独立查询 1.87ms → 合并后 0.78ms。
        """
        params = {
            "l": media.video_list_id,
            "s": media.video_season_id,
            "e": media.video_episode_id,
        }
        if all(v is None for v in params.values()):
            return []
        row = session.execute(
            text(
                """
                SELECT
                  EXISTS(SELECT 1 FROM video_list    WHERE id = :l),
                  EXISTS(SELECT 1 FROM video_season  WHERE id = :s),
                  EXISTS(SELECT 1 FROM video_episode WHERE id = :e)
                """
            ),
            params,
        ).first()
        has = list(row) if row is not None else [0, 0, 0]
        missing: List[str] = []
        for idx, (column, label, _model) in enumerate(self._MEDIA_PARENT_MODELS):
            if getattr(media, column, None) is not None and not has[idx]:
                missing.append(label)
        return missing

    def classify_content_hashes(
        self, session: Session, hashes: Iterable[Optional[str]]
    ) -> Dict[Optional[str], Optional[VideoMedia]]:
        """批量预分类：把一批 content_hash 映射到库里已存在的媒体行。

        批量入库（一部剧几十集）时，用 **1 条 SQL** 换掉 N 次「撞唯一键的失败 INSERT」：
        后者实测中位 1.2ms、均值 9ms（回滚代价），N 大时省得非常明显。
        返回 {原始 hash: 已存在的 media 行 or None}。

        这只是**优化**：并发竞争时仍可能撞到索引，最终由 ``create_media_healing`` 兜底。
        """
        wanted: Dict[Optional[str], Optional[str]] = {
            h: self._normalize_content_hash(h) for h in hashes if h
        }
        values = sorted({v for v in wanted.values() if v})
        found: Dict[str, VideoMedia] = {}
        for i in range(0, len(values), 500):
            part = values[i : i + 500]
            for m in (
                session.query(VideoMedia)
                .filter(VideoMedia.content_hash.in_(part))
                .all()
            ):
                found[m.content_hash] = m
        return {h: found.get(norm) for h, norm in wanted.items()}  # type: ignore[arg-type]

    def purge_orphan_media(self, session: Session, media: VideoMedia) -> bool:
        """清掉一条父级已消失的残留媒体行（并清理空父级），释放其 content_hash。"""
        logger.warning(
            f"清理孤儿残留媒体: media_id={media.id} "
            f"video_list_id={media.video_list_id} content_hash={str(media.content_hash)[:24]}"
        )
        return self._hard_delete_media_one(session, media, media.content_hash or "")

    def create_media_healing(
        self,
        session: Session,
        content_hash: Optional[str] = None,
        known_conflict: Optional[VideoMedia] = None,
        **kwargs: Any,
    ) -> Optional[VideoMedia]:
        """``create_media`` 的健壮包装：content_hash 撞唯一索引时区分两种情况。

        ``video_media.content_hash`` 上有**全局唯一**索引（``uq_video_media_content_hash``，
        不分 video_list）。历史孤儿数据（父级列表已被裸删、只在库里留了 media 行）
        会把这个哈希永久占住，导致同一个文件之后再也插不进来，而异常被上层当作
        「媒体已存在」吞掉 —— 表现就是 Media Tracker 里有 N 个版本、库里只有一半。

        设计上保留「先 INSERT、撞了才算」的快路径：

        * 哈希不重复（绝大多数情况）：**零额外查询**，只是 ``try/except`` 外壳；
        * 冲突行父级健康 → 真重复，返回 ``None``（调用方按「跳过」处理）；
        * 冲突行父级已消失 → 孤儿残留，清掉残留后**重试插入**（自愈）；
          重试仍冲突则返回 ``None``，绝不无限重试（最多 2 次 INSERT）。

        ``known_conflict`` 供批量入库调用方传入预分类结果：已确认是健康重复时
        连那次失败的 INSERT 也省掉（直接返回 None）；已确认是孤儿就直接清理后插入。

        不是 content_hash 造成的 IntegrityError（其他唯一约束）原样抛出。
        """
        if known_conflict is not None:
            if not self._media_missing_parents(session, known_conflict):
                logger.info(
                    f"媒体已存在（content_hash 已被 video_list={known_conflict.video_list_id} "
                    f"media_id={known_conflict.id} 占用），跳过: {str(kwargs.get('path_url', ''))[:80]}"
                )
                return None
            self.purge_orphan_media(session, known_conflict)

        for attempt in (1, 2):
            try:
                return self.create_media(
                    session=session, content_hash=content_hash, **kwargs
                )
            except IntegrityError:
                if not content_hash:
                    raise
                existing = self._find_media_by_content_hash(session, content_hash)
                if existing is None:
                    # 冲突不是这个哈希造成的，交给调用方
                    raise
                missing = self._media_missing_parents(session, existing)
                if attempt == 1 and missing:
                    self.purge_orphan_media(session, existing)
                    continue
                logger.info(
                    f"媒体已存在（content_hash 已被 video_list={existing.video_list_id} "
                    f"media_id={existing.id} 占用），跳过: {str(kwargs.get('path_url', ''))[:80]}"
                )
                return None
        return None

    def _query_media_by_hash(self, session: Session, value: Optional[str]) -> List[VideoMedia]:
        """按哈希值查询全部命中媒体（候选格式: 裸值 + sha256:/md5:/sha1: 前缀，大小写无关）。"""
        if not value:
            return []
        h = value.strip().lower()
        for p in ("sha256:", "md5:", "sha1:"):
            if h.startswith(p):
                h = h[len(p):]
        cands = sorted({h, f"sha256:{h}", f"md5:{h}", f"sha1:{h}"}, key=lambda s: (len(s), s))
        return (
            session.query(VideoMedia)
            .filter(VideoMedia.content_hash.in_(cands))
            .order_by(VideoMedia.id.asc())
            .all()
        )

    def _find_media_by_content_hash(self, session: Session, sha256: str) -> Optional[VideoMedia]:
        """通过 content_hash 查找媒体记录（兼容历史多种前缀/大小写格式）。"""
        medias = self._query_media_by_hash(session, sha256)
        return medias[0] if medias else None

    def find_media_by_sha256(
        self,
        session: Session,
        sha256: str,
        file_name: Optional[str] = None,
        file_size: Optional[int] = None,
    ) -> List[VideoMedia]:
        """通过 content_hash（兼容 sha256/md5 及各历史格式）查找媒体记录，返回全部命中。

        删除事件可用的信息有限，这里逐级放宽匹配：
        1. content_hash 精确（多前缀候选、大小写无关）——覆盖正常的 sha256:64hex 行；
        2. path_url 含裸哈希——覆盖 content_hash 缺失但 URL 里嵌了哈希的旧行；
        3. （file_name + file_size）—— path_url 末尾带该文件名且大小一致，
           覆盖历史畸形格式（如 sha256:<32位hex>）与 content_hash 为空的行，
           解决“删一部剧后残留几集”的问题。
        """
        if not sha256:
            return []
        results, seen = [], set()

        for m in self._query_media_by_hash(session, sha256):
            if m.id not in seen:
                seen.add(m.id)
                results.append(m)
        if results:
            return results

        # 兜底1: content_hash 不匹配（可能为空），但 path_url 里嵌了同样的哈希
        h = sha256.strip().lower()
        for m in (
            session.query(VideoMedia)
            .filter(VideoMedia.path_url.contains(h))
            .order_by(VideoMedia.id.asc())
            .all()
        ):
            if m.id not in seen:
                seen.add(m.id)
                results.append(m)

        # 兜底2: 按事件携带的原始文件名 + 文件大小匹配（URL 末尾即文件名）
        if not results and file_name and file_size is not None:
            base = Path(file_name).name
            if base:
                tails = [
                    self._like_escape(base),
                    self._like_escape(quote(base, safe="")),
                ]
                conds = [VideoMedia.path_url.like(f"%{t}") for t in tails]
                query = session.query(VideoMedia).filter(
                    or_(
                        VideoMedia.file_size == file_size,
                        VideoMedia.file_size.is_(None),
                    )
                )
                for m in (
                    query.filter(or_(*conds))
                    .order_by(VideoMedia.id.asc())
                    .limit(50)
                    .all()
                ):
                    if m.id not in seen:
                        seen.add(m.id)
                        results.append(m)
        return results

    @staticmethod
    def _like_escape(s: str) -> str:
        """转义 LIKE 通配符，避免文件名中的 %/_ 干扰匹配。"""
        return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def get_media_by_episode(
        self, session: Session, video_episode_id: int
    ) -> List[VideoMedia]:
        """获取剧集的所有媒体资源"""
        return session.query(VideoMedia).filter(
            and_(
                VideoMedia.video_episode_id == video_episode_id,
                VideoMedia.deleted_at.is_(None),
            )
        ).all()

    def get_media_by_video_list(
        self, session: Session, video_list_id: int
    ) -> List[VideoMedia]:
        """获取电影的所有媒体资源"""
        return session.query(VideoMedia).filter(
            and_(
                VideoMedia.video_list_id == video_list_id,
                VideoMedia.video_episode_id.is_(None),
                VideoMedia.deleted_at.is_(None),
            )
        ).all()

    def hard_delete_media_cascade(
        self,
        session: Session,
        sha256: str,
        file_name: Optional[str] = None,
        file_size: Optional[int] = None,
    ) -> bool:
        """
        硬删除媒体记录并级联清理空父级（支持同哈希多条命中逐条清理）。

        删除链: VideoMedia -> VideoEpisode(空) -> VideoSeason(空) -> VideoList(空)
        每级只在上二级删除后无剩余记录时继续向上级联。

        查找不局限于 content_hash 精确匹配：
        - 兼容历史 md5:/sha256:/无前缀 等各类格式（大小写无关）；
        - 精确匹配不到时按 path_url 中的哈希、以及（file_name+file_size）对应的
          文件名做兜底，解决“删一部剧后残留几集”的历史畸形数据问题。
        """
        medias = self.find_media_by_sha256(
            session, sha256, file_name=file_name, file_size=file_size
        )
        if not medias:
            logger.warning(
                f"未找到 sha256={sha256[:16]}... 的媒体记录"
                + (f"（file_name={file_name!r}）" if file_name else "")
            )
            return False

        deleted_any = False
        for media in medias:
            if self._hard_delete_media_one(session, media, sha256):
                deleted_any = True
        return deleted_any

    def _hard_delete_media_one(self, session: Session, media: VideoMedia, sha256: str) -> bool:
        """删除单条媒体记录并级联清理空父级（内部方法，供批量删除循环调用）。"""
        episode_id = media.video_episode_id
        season_id = media.video_season_id
        list_id = media.video_list_id

        # 删除关联播放记录
        session.query(UserVideoRecord).filter(
            UserVideoRecord.video_media_id == media.id
        ).delete(synchronize_session=False)

        # 删除关联字幕
        session.query(VideoSubtitle).filter(
            VideoSubtitle.video_media_id == media.id
        ).delete(synchronize_session=False)

        # 删除媒体记录（bulk delete + rowcount 校验：0 行命中说明已被并发删除，
        # 不再误报"已级联删除成功"）
        deleted_rows = session.query(VideoMedia).filter(
            VideoMedia.id == media.id
        ).delete(synchronize_session=False)
        session.flush()
        if deleted_rows == 0:
            # 记录已被并发删除（双实例/重复事件竞争），级联清理无需再做
            logger.info(
                f"media (sha256={sha256[:16]}...) 已被并发删除，跳过级联清理"
            )
            return True

        # 级联删除空 Episode
        if episode_id:
            remaining_media = session.query(VideoMedia).filter(
                VideoMedia.video_episode_id == episode_id
            ).count()
            if remaining_media == 0:
                # 删除关联播放记录
                session.query(UserVideoRecord).filter(
                    UserVideoRecord.video_episode_id == episode_id
                ).delete(synchronize_session=False)
                session.query(VideoImage).filter(
                    VideoImage.relation_type == RelationType.VIDEO_EPISODE,
                    VideoImage.relation_id == episode_id,
                ).delete(synchronize_session=False)
                episode = session.get(VideoEpisode, episode_id)
                if episode:
                    session.delete(episode)
                    session.flush()

        # 级联删除空 Season
        if season_id:
            remaining_episodes = session.query(VideoEpisode).filter(
                VideoEpisode.video_season_id == season_id
            ).count()
            if remaining_episodes == 0:
                session.query(VideoImage).filter(
                    VideoImage.relation_type == RelationType.VIDEO_SEASON,
                    VideoImage.relation_id == season_id,
                ).delete(synchronize_session=False)
                season_obj = session.get(VideoSeason, season_id)
                if season_obj:
                    session.delete(season_obj)
                    session.flush()

        # 级联删除空 VideoList
        if list_id:
            remaining_seasons = session.query(VideoSeason).filter(
                VideoSeason.video_list_id == list_id
            ).count()
            if remaining_seasons == 0:
                # 额外检查：是否有剩余的 VideoMedia 直接引用该列表（电影类型）
                remaining_media = session.query(VideoMedia).filter(
                    VideoMedia.video_list_id == list_id
                ).count()
                if remaining_media > 0:
                    logger.info("列表 %s 仍有 %s 条媒体记录，保留列表", list_id, remaining_media)
                else:
                    # 删除关联播放记录
                    session.query(UserVideoRecord).filter(
                        UserVideoRecord.video_list_id == list_id
                    ).delete(synchronize_session=False)
                    session.query(VideoImage).filter(
                        VideoImage.relation_type == RelationType.VIDEO_LIST,
                        VideoImage.relation_id == list_id,
                    ).delete(synchronize_session=False)
                    # 清理作品级标签、合集归属与评分
                    session.query(VideoTag).filter(
                        VideoTag.video_list_id == list_id
                    ).delete(synchronize_session=False)
                    session.query(VideoCollectionItem).filter(
                        VideoCollectionItem.video_list_id == list_id
                    ).delete(synchronize_session=False)
                    session.query(VideoRating).filter(
                        VideoRating.video_list_id == list_id
                    ).delete(synchronize_session=False)
                    video_list = session.get(VideoList, list_id)
                    if video_list:
                        session.delete(video_list)
                        session.flush()

        logger.info(f"已级联删除 media (sha256={sha256[:16]}...) 及其空父级")
        return True

    # ============================================================
    # 字幕操作
    # ============================================================

    def create_subtitle(
        self,
        session: Session,
        video_media_id: int,
        path_url: str,
        path_type: str = PathType.URL,
        title: Optional[str] = None,
        codec: Optional[str] = None,
        language: Optional[str] = None,
        user_id: Optional[int] = None,
        is_default: int = 0,
    ) -> VideoSubtitle:
        """
        创建字幕

        Args:
            session: 数据库会话
            video_media_id: 媒体ID
            path_url: 字幕地址
            path_type: 路径类型
            title: 字幕标题
            codec: 编码格式
            language: 语言
            user_id: 上传用户ID
            is_default: 是否默认

        Returns:
            VideoSubtitle 实例
        """
        subtitle = VideoSubtitle(
            video_media_id=video_media_id,
            user_id=user_id or self.default_user_id,
            title=title,
            codec=codec,
            path_type=path_type,
            path_url=path_url,
            language=language,
            is_default=is_default,
        )
        session.add(subtitle)
        session.flush()
        logger.info(f"创建字幕: {title} (ID: {subtitle.id})")
        return subtitle

    # ============================================================
    # 图片操作
    # ============================================================

    def create_image(
        self,
        session: Session,
        relation_type: str,
        relation_id: int,
        path_url: str,
        image_type: str = ImageType.PRIMARY,
        path_type: str = PathType.TMDB,
    ) -> VideoImage:
        """
        创建图片

        Args:
            session: 数据库会话
            relation_type: 关联类型 (vl/vs/ve)
            relation_id: 关联ID
            path_url: 图片路径
            image_type: 图片类型 (Primary/Backdrop/Thumb/Logo)
            path_type: 路径类型 (tmdb/douban/url)

        Returns:
            VideoImage 实例
        """
        # 检查是否已存在相同类型的图片
        existing = session.query(VideoImage).filter(
            and_(
                VideoImage.relation_type == relation_type,
                VideoImage.relation_id == relation_id,
                VideoImage.type == image_type,
                VideoImage.path_url == path_url,
                VideoImage.deleted_at.is_(None),
            )
        ).first()

        if existing:
            return existing

        image = VideoImage(
            type=image_type,
            relation_type=relation_type,
            relation_id=relation_id,
            path_type=path_type,
            path_url=path_url,
        )
        session.add(image)
        session.flush()
        return image

    def add_poster(
        self,
        session: Session,
        relation_type: str,
        relation_id: int,
        poster_path: str,
        path_type: str = PathType.TMDB,
    ):
        """添加海报"""
        return self.create_image(
            session=session,
            relation_type=relation_type,
            relation_id=relation_id,
            path_url=poster_path,
            image_type=ImageType.PRIMARY,
            path_type=path_type,
        )

    def add_backdrop(
        self,
        session: Session,
        relation_type: str,
        relation_id: int,
        backdrop_path: str,
        path_type: str = PathType.TMDB,
    ):
        """添加背景图"""
        return self.create_image(
            session=session,
            relation_type=relation_type,
            relation_id=relation_id,
            path_url=backdrop_path,
            image_type=ImageType.BACKDROP,
            path_type=path_type,
        )

    def add_still(
        self,
        session: Session,
        relation_type: str,
        relation_id: int,
        still_path: str,
        path_type: str = PathType.TMDB,
    ):
        """添加剧照"""
        return self.create_image(
            session=session,
            relation_type=relation_type,
            relation_id=relation_id,
            path_url=still_path,
            image_type=ImageType.THUMB,
            path_type=path_type,
        )

    # ============================================================
    # People 操作
    # ============================================================

    def upsert_people(
        self,
        session: Session,
        tmdb_id: str,
        name: str,
        original_name: Optional[str] = None,
        gender: Optional[int] = None,
        profile_path: Optional[str] = None,
        known_for_department: Optional[str] = None,
        people_type: str = "",
    ) -> Optional[int]:
        """
        Upsert video_people 记录，并写入头像 image

        Args:
            people_type: 写入 video_people.type（Actor / Director / Writer …）。
                emby 端 ``formatPeople`` 读的就是这一列，之前一直空着。

        Returns:
            people.id 或 None
        """
        if tmdb_id is None or not str(tmdb_id).strip().isdigit():
            logger.debug(f"跳过无有效 TMDB ID 的人物: {name!r}")
            return None
        tmdb_id_int = int(str(tmdb_id).strip())

        existing = session.query(VideoPeople).filter(
            VideoPeople.tmdb_id == tmdb_id_int
        ).first()

        if existing:
            # 补齐历史行缺失的 type / original_name（不改已有值）
            filled = False
            if people_type and not existing.type:
                existing.type = people_type
                filled = True
            if original_name and not existing.original_name:
                existing.original_name = original_name
                filled = True
            if filled:
                session.flush()
            if profile_path:
                existing_img = session.query(VideoImage).filter(
                    and_(
                        VideoImage.relation_type == RelationType.VIDEO_PEOPLE,
                        VideoImage.relation_id == existing.id,
                        VideoImage.deleted_at.is_(None),
                    )
                ).first()
                if not existing_img:
                    self.create_image(
                        session=session,
                        relation_type=RelationType.VIDEO_PEOPLE,
                        relation_id=existing.id,
                        path_url=profile_path,
                        image_type=ImageType.PRIMARY,
                    )
            return existing.id

        # 用 savepoint 而不是 rollback：upsert 跑在调用方事务内，
        # 直接 rollback 会把同事务里刚建的 video_list/海报一起回滚
        savepoint = session.begin_nested()
        try:
            people = VideoPeople(
                tmdb_id=tmdb_id_int,
                name=name,
                name_en=original_name,
                original_name=original_name,
                gender=gender,
                profile_path=profile_path,
                known_for_department=known_for_department,
                type=people_type or "",
            )
            session.add(people)
            session.flush()
        except IntegrityError:
            savepoint.rollback()
            existing = session.query(VideoPeople).filter(
                VideoPeople.tmdb_id == tmdb_id_int
            ).first()
            if existing:
                return existing.id
            raise
        else:
            savepoint.commit()

        if profile_path:
            self.create_image(
                session=session,
                relation_type=RelationType.VIDEO_PEOPLE,
                relation_id=people.id,
                path_url=profile_path,
                image_type=ImageType.PRIMARY,
            )

        logger.debug(f"创建 people: {name} (tmdb_id={tmdb_id}, id={people.id})")
        return people.id

    # 允许写入 video_list.peoples 的剧组成员职务
    _CREW_JOBS = ("Director", "Writer", "Producer", "Creator", "Screenplay")

    def _peoples_from_credits(
        self,
        session: Session,
        cast: List[Dict[str, Any]],
        crew: List[Dict[str, Any]],
        max_cast: int = 15,
    ) -> List[Dict[str, Any]]:
        """把 TMDB credits 的 cast/crew 转成 video_list.peoples 条目。

        条目结构沿用 emya 约定：``{"id": <video_people.id>, "role": <角色名>, "type": <Actor/职务>}``。
        角色名（`character`）只存在于这份 JSON 里，video_people 表没有 role 列。

        兼容两种来源：
        * TMDB credits（带 id/character/gender/profile_path）—— import_by_path 主链路；
        * renamer ``metadata["cast"]/[\"crew\"]``（带 id/character，无 gender）—— 元数据入库链路。
        """
        entries: List[Dict[str, Any]] = []
        for item in (cast or [])[:max_cast]:
            if not isinstance(item, dict):
                continue
            pid = self.upsert_people(
                session=session,
                tmdb_id=str(item.get("id", "")),
                name=item.get("name", ""),
                original_name=item.get("original_name"),
                gender=item.get("gender"),
                profile_path=item.get("profile_path"),
                known_for_department=item.get("known_for_department"),
                people_type="Actor",
            )
            if pid:
                entries.append(
                    {"id": pid, "role": item.get("character", "") or "", "type": "Actor"}
                )

        seen_tmdb_ids: set = set()
        for item in crew or []:
            if not isinstance(item, dict):
                continue
            tid = str(item.get("id", "") or "")
            job = item.get("job", "") or ""
            if not tid or tid in seen_tmdb_ids:
                continue
            if job not in self._CREW_JOBS:
                continue
            seen_tmdb_ids.add(tid)
            pid = self.upsert_people(
                session=session,
                tmdb_id=tid,
                name=item.get("name", ""),
                original_name=item.get("original_name"),
                gender=item.get("gender"),
                profile_path=item.get("profile_path"),
                known_for_department=item.get("known_for_department"),
                people_type=job,
            )
            if pid:
                entries.append({"id": pid, "role": "", "type": job})
        return entries

    def _merge_peoples(
        self,
        session: Session,
        video_list: VideoList,
        entries: List[Dict[str, Any]],
    ) -> bool:
        """把新条目合并进 ``video_list.peoples``（按 video_people.id 去重）。

        旧实现是 ``if not video_list.peoples`` 才写入 —— 已有条目永不刷新，
        改季集/重识别后演员一直是第一次写入的旧值。现在改为合并：
        已有条目补齐/更新 role、type，新人只追加。

        存储格式修复：旧代码把 ``json.dumps(...)`` 赋给 JSON 列，导致库里存成
        JSON **STRING**（现网 44,981 行全如此），emya 的 ``JSON_CONTAINS(peoples, '{"id":..}')``
        根本匹配不到。现在直接赋 Python list，落库为真正的 JSON 数组；
        读取时兼容历史 string 格式。

        Returns:
            是否发生了变更
        """
        if not entries:
            return False

        raw = video_list.peoples
        items: List[Dict[str, Any]] = []
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    items = parsed
            except Exception:
                items = []
        elif isinstance(raw, list):
            items = list(raw)

        by_id: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []
        for item in items:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            key = str(item["id"])
            if key not in by_id:
                order.append(key)
            by_id[key] = item

        changed = False
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("id") is None:
                continue
            key = str(entry["id"])
            old = by_id.get(key)
            if old is None:
                by_id[key] = dict(entry)
                order.append(key)
                changed = True
                continue
            for field in ("role", "type"):
                new_value = entry.get(field)
                if new_value and old.get(field) != new_value:
                    old[field] = new_value
                    changed = True

        if changed:
            video_list.peoples = [by_id[k] for k in order]
            session.flush()
        return changed

    def _apply_peoples_from_tmdb_data(
        self,
        session: Session,
        video_list: VideoList,
        tmdb_data: Dict[str, Any],
    ) -> None:
        """元数据入库链路：把 tmdb_data 里的 peoples / cast / crew 统一写入。

        修复点：renamer 产出的是 ``metadata["cast"]/[\"crew\"]``（键名 cast/crew），
        而 import_from_metadata 之前只取 ``metadata["peoples"]`` —— 永远为 None，
        导致元数据入库链路的演职人员完全丢失。
        """
        entries: List[Dict[str, Any]] = []

        raw = tmdb_data.get("peoples")
        if isinstance(raw, list):
            entries.extend(
                [p for p in raw if isinstance(p, dict) and p.get("id") is not None]
            )
        elif isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    entries.extend(
                        [p for p in parsed if isinstance(p, dict) and p.get("id") is not None]
                    )
            except Exception:
                pass

        entries.extend(
            self._peoples_from_credits(
                session, tmdb_data.get("cast") or [], tmdb_data.get("crew") or []
            )
        )
        self._merge_peoples(session, video_list, entries)

    # ============================================================
    # TMDB 分类/标签/合集/评分（与 go-emya admin/taxonomy.go 对齐）
    # ============================================================

    @staticmethod
    def _normalize_genre_names(genres: Any) -> List[str]:
        names: List[str] = []
        if not isinstance(genres, (list, tuple)):
            return names
        for item in genres:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
            elif isinstance(item, str):
                name = item.strip()
            elif item is None:
                name = ""
            else:
                name = str(item).strip()
            if name and name not in names:
                names.append(name)
        return names

    @staticmethod
    def _extract_tmdb_keywords(raw: Any) -> List[Dict[str, Any]]:
        """归一化 TMDB keywords：电影为 {"keywords": [...]}，剧集为 {"results": [...]}。"""
        if isinstance(raw, dict):
            inner = raw.get("keywords")
            if inner is None:
                inner = raw.get("results")
            raw = inner if isinstance(inner, list) else []
        if not isinstance(raw, (list, tuple)):
            return []
        out: List[Dict[str, Any]] = []
        for item in raw:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                if name:
                    out.append({"id": item.get("id"), "name": name})
            elif isinstance(item, str):
                name = item.strip()
                if name:
                    out.append({"id": None, "name": name})
        return out

    @staticmethod
    def _extract_collection(details: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        col = details.get("belongs_to_collection")
        if not isinstance(col, dict):
            col = details.get("collection")
        if isinstance(col, dict):
            cid = col.get("id")
            name = str(col.get("name") or "").strip()
            if cid not in (None, "", 0, "0"):
                return str(cid).strip(), name
        cid = details.get("collection_id")
        if cid not in (None, "", 0, "0"):
            return str(cid).strip(), str(details.get("collection_name") or "").strip()
        return None

    def _replace_video_tags(
        self,
        session: Session,
        video_list_id: int,
        keywords: List[Dict[str, Any]],
    ) -> bool:
        """用 TMDB keywords 覆盖一条影片的 video_tag；名称集合没变时不写库。"""
        want: Dict[str, str] = {}
        for kw in keywords:
            name = str(kw.get("name") or "").strip()
            if not name:
                continue
            kw_id = kw.get("id")
            key = str(kw_id).strip() if kw_id not in (None, "", 0, "0") else name
            want[key] = name

        old = (
            session.query(VideoTag)
            .filter(VideoTag.video_list_id == video_list_id)
            .all()
        )
        if len(old) == len(want) and all(
            want.get(str(row.tmdb_id)) == row.name for row in old
        ):
            return False

        for row in old:
            session.delete(row)
        if old:
            session.flush()
        for tmdb_id, name in want.items():
            session.add(
                VideoTag(video_list_id=video_list_id, tmdb_id=tmdb_id, name=name)
            )
        session.flush()
        return True

    def _sync_list_collection(
        self,
        session: Session,
        video_list: VideoList,
        collection: Optional[Tuple[str, str]],
    ) -> bool:
        """把电影挂到 TMDB 合集；没有合集时移除旧关联。"""
        if not collection:
            deleted = (
                session.query(VideoCollectionItem)
                .filter(VideoCollectionItem.video_list_id == video_list.id)
                .delete(synchronize_session=False)
            )
            return deleted > 0

        tmdb_id, name = collection
        col = (
            session.query(VideoCollection)
            .filter(VideoCollection.tmdb_id == tmdb_id)
            .first()
        )
        changed = False
        if col is None:
            col = VideoCollection(tmdb_id=tmdb_id, name=name or "")
            session.add(col)
            session.flush()
            changed = True
        elif name and col.name != name:
            col.name = name
            changed = True

        link = (
            session.query(VideoCollectionItem)
            .filter(
                VideoCollectionItem.collection_id == col.id,
                VideoCollectionItem.video_list_id == video_list.id,
            )
            .first()
        )
        if link is None:
            session.add(
                VideoCollectionItem(
                    collection_id=col.id, video_list_id=video_list.id
                )
            )
            changed = True
        deleted = (
            session.query(VideoCollectionItem)
            .filter(
                VideoCollectionItem.video_list_id == video_list.id,
                VideoCollectionItem.collection_id != col.id,
            )
            .delete(synchronize_session=False)
        )
        if deleted:
            changed = True
        if changed:
            session.flush()
        return changed

    def _apply_list_rating(
        self,
        session: Session,
        video_list_id: int,
        details: Dict[str, Any],
        source: str = "tmdb",
    ) -> bool:
        raw = details.get("vote_average")
        if raw is None:
            raw = details.get("rating")
        try:
            rating = float(raw)
        except (TypeError, ValueError):
            return False
        if rating <= 0:
            return False
        try:
            votes = int(details.get("vote_count") or details.get("votes") or 0)
        except (TypeError, ValueError):
            votes = 0

        row = (
            session.query(VideoRating)
            .filter(
                VideoRating.video_list_id == video_list_id,
                VideoRating.source == source,
            )
            .first()
        )
        if row is None:
            session.add(
                VideoRating(
                    video_list_id=video_list_id,
                    source=source,
                    rating=rating,
                    votes=votes,
                )
            )
            session.flush()
            return True
        if row.rating == rating and int(row.votes or 0) == votes:
            return False
        row.rating = rating
        row.votes = votes
        session.flush()
        return True

    def _apply_tmdb_taxonomy(
        self,
        session: Session,
        video_list: VideoList,
        details: Dict[str, Any],
        collection_complete: bool = False,
    ) -> None:
        """把 TMDB details 里的分类、关键词标签、合集、评分同步到库。

        - genres 继续写 video_list.genres（字符串数组），同时补 video_genre；
        - keywords 写 video_tag（VideoListID + TmdbID 唯一）；
        - 电影合集写 video_collection + video_collection_item；
        - vote_average/vote_count 写 video_rating（source=tmdb，0 分不覆盖）。
        """
        if not details or not isinstance(details, dict):
            return

        if details.get("genres"):
            raw_genres = details.get("genres")
            names = self._normalize_genre_names(raw_genres)
            if names:
                if video_list.genres != names:
                    video_list.genres = names
                    session.flush()
                self.create_genres_from_list(session, raw_genres)

        if "keywords" in details and details.get("keywords") is not None:
            self._replace_video_tags(
                session,
                video_list.id,
                self._extract_tmdb_keywords(details.get("keywords")),
            )

        if video_list.video_type == VideoType.MOVIE:
            if collection_complete or any(
                k in details
                for k in ("belongs_to_collection", "collection", "collection_id")
            ):
                self._sync_list_collection(
                    session, video_list, self._extract_collection(details)
                )
        elif collection_complete:
            self._sync_list_collection(session, video_list, None)

        self._apply_list_rating(session, video_list.id, details)

    # ============================================================
    # TMDB 富信息补全（与 ImportMedia.ts 一致）
    # ============================================================

    def _enrich_video_list_from_tmdb(
        self,
        session: Session,
        video_list: VideoList,
        details: Dict[str, Any],
    ) -> None:
        """
        TMDB 富信息补全 video_list：description, poster, backdrop, peoples

        与 ImportMedia.ts findOrCreateVideoList 一致
        details 由调用方预取（import_by_path 中在事务外获取）
        """
        try:
            if not details:
                return

            if details.get('poster_path'):
                self.add_poster(
                    session, RelationType.VIDEO_LIST, video_list.id,
                    details['poster_path']
                )
            if details.get('backdrop_path'):
                self.add_backdrop(
                    session, RelationType.VIDEO_LIST, video_list.id,
                    details['backdrop_path']
                )
            if details.get('overview') and not video_list.description:
                video_list.description = details['overview']
                session.flush()

            credits_data = details.get('credits') or {}
            entries = self._peoples_from_credits(
                session,
                credits_data.get('cast') or [],
                credits_data.get('crew') or [],
            )
            if entries:
                self._merge_peoples(session, video_list, entries)

            self._apply_tmdb_taxonomy(
                session, video_list, details, collection_complete=True
            )

            logger.info(f"TMDB 富信息写入成功: {video_list.title} (id={video_list.id})")
        except Exception as e:
            logger.warning(f"TMDB 富信息补全失败 (video_list id={video_list.id}): {e}")

    def _enrich_season_from_tmdb(
        self,
        session: Session,
        season_obj: VideoSeason,
        season_details: Dict[str, Any],
    ) -> None:
        """
        TMDB 季富信息补全：poster, description

        与 ImportMedia.ts findOrCreateSeason 一致
        season_details 由调用方预取（import_by_path 中在事务外获取）
        """
        try:
            if not season_details:
                return

            if season_details.get('poster_path'):
                self.add_poster(
                    session, RelationType.VIDEO_SEASON, season_obj.id,
                    season_details['poster_path']
                )
            if season_details.get('overview') and not season_obj.description:
                season_obj.description = season_details['overview']
                session.flush()
        except Exception as e:
            logger.warning(f"TMDB 季富信息补全失败 (season id={season_obj.id}): {e}")

    def _enrich_episode_from_tmdb(
        self,
        session: Session,
        episode_obj: VideoEpisode,
        episode_data: Dict[str, Any],
    ) -> None:
        """
        TMDB 集富信息补全：still, description

        与 ImportMedia.ts findOrCreateEpisode 一致
        episode_data 由调用方预取（import_by_path 中在事务外从 season_details 中提取）
        """
        try:
            if not episode_data:
                return

            if episode_data.get('still_path'):
                self.create_image(
                    session=session,
                    relation_type=RelationType.VIDEO_EPISODE,
                    relation_id=episode_obj.id,
                    path_url=episode_data['still_path'],
                    image_type=ImageType.PRIMARY,
                )
            if episode_data.get('overview') and not episode_obj.description:
                episode_obj.description = episode_data['overview']
                session.flush()
        except Exception as e:
            logger.warning(f"TMDB 集富信息补全失败 (episode id={episode_obj.id}): {e}")

    # ============================================================
    # 类型操作
    # ============================================================

    def create_genre(
        self,
        session: Session,
        tmdb_id: int,
        name: str,
    ) -> VideoGenre:
        """
        创建或获取类型

        Args:
            session: 数据库会话
            tmdb_id: TMDB 类型 ID
            name: 类型名称

        Returns:
            VideoGenre 实例
        """
        # 检查是否已存在
        genre = session.query(VideoGenre).filter(
            VideoGenre.tmdb_id == tmdb_id
        ).first()

        if genre:
            return genre

        genre = VideoGenre(
            tmdb_id=tmdb_id,
            name=name,
        )
        session.add(genre)
        session.flush()
        logger.debug(f"创建类型: {name} (TMDB ID: {tmdb_id})")
        return genre

    def create_genres_from_list(
        self,
        session: Session,
        genres: List[Any],
    ) -> List[VideoGenre]:
        """
        从类型列表创建类型记录

        支持多种格式：
        - [{"id": 1, "name": "动作"}, ...]  # TMDB 标准格式
        - ["动作", "科幻", ...]  # 名称列表格式

        Args:
            session: 数据库会话
            genres: 类型列表

        Returns:
            VideoGenre 列表
        """
        if not genres:
            return []

        created_genres = []
        for genre_data in genres:
            if isinstance(genre_data, dict):
                # TMDB 标准格式: {"id": 1, "name": "动作"}
                tmdb_id = genre_data.get("id")
                name = genre_data.get("name", "")
            elif isinstance(genre_data, str):
                # 名称列表格式: "动作"
                # 使用名称的哈希值作为临时 tmdb_id（负数表示非标准）
                name = genre_data.strip()
                tmdb_id = -abs(hash(name)) % (10 ** 9)  # 生成一个负数的伪 ID
            elif isinstance(genre_data, int):
                # 只有 ID 的情况
                tmdb_id = genre_data
                name = str(genre_data)
            else:
                continue

            if name:
                try:
                    genre = self.create_genre(session, tmdb_id, name)
                    created_genres.append(genre)
                except Exception as e:
                    logger.warning(f"创建类型失败: {name}, 错误: {e}")

        return created_genres

    # ============================================================
    # 高级入库方法
    # ============================================================

    def import_tv_show(
        self,
        tmdb_data: Dict[str, Any],
        video_library_id: int,
        media_files: Optional[List[Dict[str, Any]]] = None,
        subtitles: Optional[List[Dict[str, Any]]] = None,
        content_hash: Optional[str] = None,
    ) -> VideoList:
        """
        导入电视剧完整信息

        Args:
            tmdb_data: TMDB 数据，包含剧集信息、季信息、集信息
            video_library_id: 媒体库ID
            media_files: 媒体文件列表
            subtitles: 字幕列表
            content_hash: 文件 SHA256 hash（去重用）

        Returns:
            VideoList 实例
        """
        with self.db.session_scope() as session:
            # 1. 创建视频列表
            video_list = self.get_video_by_tmdb_id(
                session, tmdb_data["tmdb_id"], VideoType.TV
            )

            if video_list is None:
                video_list = self.create_video_list(
                    session=session,
                    video_library_id=video_library_id,
                    video_type=VideoType.TV,
                    title=tmdb_data.get("title"),
                    origin_title=tmdb_data.get("origin_title"),
                    description=tmdb_data.get("description"),
                    date_air=tmdb_data.get("date_air"),
                    runtime=tmdb_data.get("runtime"),
                    tmdb_id=str(tmdb_data.get("tmdb_id")) if tmdb_data.get("tmdb_id") else None,
                    tagline=tmdb_data.get("tagline"),
                    genres=tmdb_data.get("genres"),
                    peoples=tmdb_data.get("peoples"),
                )

            # 1.1 添加海报和背景（无论视频是否新建都尝试添加）
            if tmdb_data.get("poster_path"):
                self.add_poster(
                    session, RelationType.VIDEO_LIST, video_list.id,
                    tmdb_data["poster_path"]
                )
            if tmdb_data.get("backdrop_path"):
                self.add_backdrop(
                    session, RelationType.VIDEO_LIST, video_list.id,
                    tmdb_data["backdrop_path"]
                )

            # 1.5 演职人员（role/type 写入 peoples，video_people.type 同步）
            self._apply_peoples_from_tmdb_data(session, video_list, tmdb_data)

            # 1.6 分类/标签/合集/评分
            try:
                self._apply_tmdb_taxonomy(session, video_list, tmdb_data)
            except Exception as e:
                logger.warning(f"TMDB 分类/标签写入失败 (video_list id={video_list.id}): {e}")

            # 2. 创建季和集
            seasons_data = tmdb_data.get("seasons", [])
            for season_data in seasons_data:
                season_number = season_data.get("season_number")
                if season_number == 0:  # 跳过特别篇
                    continue

                season = self.get_season(session, video_list.id, season_number)
                if season is None:
                    season = self.create_season(
                        session=session,
                        video_list_id=video_list.id,
                        season_number=season_number,
                        title=season_data.get("title"),
                        description=season_data.get("description"),
                        date_air=season_data.get("date_air"),
                    )

                # 添加季海报（无论季是否新建都尝试添加）
                if season_data.get("poster"):
                    self.add_poster(
                        session, RelationType.VIDEO_SEASON, season.id,
                        season_data["poster"]
                    )

                # 创建集
                episodes_data = season_data.get("episodes", [])
                for episode_data in episodes_data:
                    episode_number = episode_data.get("episode_number")
                    episode = self.get_episode(session, season.id, episode_number)

                    if episode is None:
                        episode = self.create_episode(
                            session=session,
                            video_list_id=video_list.id,
                            video_season_id=season.id,
                            episode_number=episode_number,
                            title=episode_data.get("title"),
                            description=episode_data.get("description"),
                            date_air=episode_data.get("date_air"),
                            runtime=episode_data.get("runtime"),
                            still=episode_data.get("still"),
                            tmdb_id=episode_data.get("tmdb_id"),
                        )

                    # 添加集剧照（无论集是否新建都尝试添加）
                    if episode_data.get("still"):
                        self.add_still(
                            session, RelationType.VIDEO_EPISODE, episode.id,
                            episode_data["still"]
                        )

            # 3. 添加媒体资源（批量预分类 → 零次无效 INSERT）
            if media_files:
                known = self.classify_content_hashes(
                    session, [mf.get("content_hash") for mf in media_files]
                ) if len(media_files) >= MEDIA_BATCH_PRECHECK else {}
                for media_file in media_files:
                    season_num = media_file.get("season_number")
                    episode_num = media_file.get("episode_number")
                    content_hash = media_file.get("content_hash")

                    season = self.get_season(session, video_list.id, season_num)
                    if season:
                        episode = self.get_episode(session, season.id, episode_num)
                        if episode:
                            self.create_media_healing(
                                session=session,
                                known_conflict=known.get(content_hash),
                                name=media_file.get("name"),
                                path_url=media_file.get("path_url"),
                                path_type=media_file.get("path_type", PathType.URL),
                                video_list_id=video_list.id,
                                video_season_id=season.id,
                                video_episode_id=episode.id,
                                file_size=media_file.get("file_size"),
                                file_second=media_file.get("file_second"),
                                file_container=media_file.get("file_container"),
                                file_resolution=media_file.get("file_resolution"),
                                file_matadata=media_file.get("file_matadata"),
                                file_chapters=media_file.get("file_chapters"),
                                content_hash=content_hash,
                            )

            # 将对象从 session 分离，使其在 session 关闭后仍可访问
            session.expunge(video_list)
            return video_list

    def import_movie(
        self,
        tmdb_data: Dict[str, Any],
        video_library_id: int,
        media_files: Optional[List[Dict[str, Any]]] = None,
        subtitles: Optional[List[Dict[str, Any]]] = None,
    ) -> VideoList:
        """
        导入电影完整信息

        Args:
            tmdb_data: TMDB 数据
            video_library_id: 媒体库ID
            media_files: 媒体文件列表
            subtitles: 字幕列表

        Returns:
            VideoList 实例
        """
        with self.db.session_scope() as session:
            # 1. 创建视频列表
            video_list = self.get_video_by_tmdb_id(
                session, tmdb_data["tmdb_id"], VideoType.MOVIE
            )

            if video_list is None:
                video_list = self.create_video_list(
                    session=session,
                    video_library_id=video_library_id,
                    video_type=VideoType.MOVIE,
                    title=tmdb_data.get("title"),
                    origin_title=tmdb_data.get("origin_title"),
                    description=tmdb_data.get("description"),
                    date_air=tmdb_data.get("date_air"),
                    runtime=tmdb_data.get("runtime"),
                    tmdb_id=str(tmdb_data.get("tmdb_id")) if tmdb_data.get("tmdb_id") else None,
                    tagline=tmdb_data.get("tagline"),
                    genres=tmdb_data.get("genres"),
                    peoples=tmdb_data.get("peoples"),
                )

                # 添加海报和背景
                if tmdb_data.get("poster_path"):
                    self.add_poster(
                        session, RelationType.VIDEO_LIST, video_list.id,
                        tmdb_data["poster_path"]
                    )
                if tmdb_data.get("backdrop_path"):
                    self.add_backdrop(
                        session, RelationType.VIDEO_LIST, video_list.id,
                        tmdb_data["backdrop_path"]
                    )

            # 1.5 演职人员（role/type 写入 peoples，video_people.type 同步）
            self._apply_peoples_from_tmdb_data(session, video_list, tmdb_data)

            # 1.6 分类/标签/合集/评分
            try:
                self._apply_tmdb_taxonomy(session, video_list, tmdb_data)
            except Exception as e:
                logger.warning(f"TMDB 分类/标签写入失败 (video_list id={video_list.id}): {e}")

            # 2. 添加媒体资源（电影直接关联 video_list；批量预分类 → 零次无效 INSERT）
            if media_files:
                known = self.classify_content_hashes(
                    session, [mf.get("content_hash") for mf in media_files]
                ) if len(media_files) >= MEDIA_BATCH_PRECHECK else {}
                for media_file in media_files:
                    content_hash = media_file.get("content_hash")

                    try:
                        self.create_media_healing(
                            session=session,
                            known_conflict=known.get(content_hash),
                            name=media_file.get("name"),
                            path_url=media_file.get("path_url"),
                            path_type=media_file.get("path_type", PathType.URL),
                            video_list_id=video_list.id,
                            file_size=media_file.get("file_size"),
                            file_second=media_file.get("file_second"),
                            file_container=media_file.get("file_container"),
                            file_resolution=media_file.get("file_resolution"),
                            file_matadata=media_file.get("file_matadata"),
                            file_chapters=media_file.get("file_chapters"),
                            content_hash=content_hash,
                        )
                    except IntegrityError:
                        logger.info(f"媒体入库跳过（非 content_hash 冲突）: {media_file.get('path_url', '')[:80]}")
                        continue

            # 将对象从 session 分离，使其在 session 关闭后仍可访问
            session.expunge(video_list)
            return video_list

    def import_from_metadata(
        self,
        metadata: Dict[str, Any],
        video_library_id: int,
        media_url: str,
        path_type: str = PathType.URL,
        default_tv_library: str = "电视剧",
        default_movie_library: str = "电影",
    ) -> VideoList:
        """
        从现有元数据导入（与 video_file_handler.py 集成）

        Args:
            metadata: 元数据字典（来自 renamer.py）
            video_library_id: 媒体库ID，为 0 或 None 时自动创建/获取默认媒体库
            media_url: 媒体URL
            path_type: 路径类型
            default_tv_library: 默认电视剧媒体库名称
            default_movie_library: 默认电影媒体库名称

        Returns:
            VideoList 实例
        """
        video_type = metadata.get("media_type", "tv")
        tmdb_id = metadata.get("tmdb_id")

        # 处理日期格式：year 可能只是年份，需要转换为完整日期
        year_value = metadata.get("year")
        date_air = None
        if year_value:
            # 如果只是年份，转换为 YYYY-01-01 格式
            if isinstance(year_value, str) and len(year_value) == 4 and year_value.isdigit():
                date_air = f"{year_value}-01-01"
            else:
                date_air = year_value

        # 构建 TMDB 数据格式
        tmdb_data = {
            "tmdb_id": tmdb_id,
            "title": metadata.get("show_name") or metadata.get("title"),
            "origin_title": metadata.get("origin_title"),
            "description": metadata.get("description"),
            "date_air": date_air,
            "runtime": metadata.get("runtime"),
            "poster_path": metadata.get("poster_path"),
            "backdrop_path": metadata.get("backdrop_path"),
            "genres": metadata.get("genres"),
            "origin_country": metadata.get("origin_country"),
            "peoples": metadata.get("peoples"),
            # renamer 产出的是 cast/crew（不是 peoples），必须一并传下去，
            # 否则元数据入库链路一条演职人员都不会写
            "cast": metadata.get("cast") or [],
            "crew": metadata.get("crew") or [],
            "tagline": metadata.get("tagline"),
            "keywords": metadata.get("keywords"),
            "belongs_to_collection": metadata.get("belongs_to_collection"),
            "vote_average": metadata.get("rating") or metadata.get("vote_average"),
            "vote_count": metadata.get("vote_count"),
        }

        # 构建媒体文件信息
        media_files = [
            {
                "name": metadata.get("show_name", "Unknown"),
                "path_url": media_url,
                "path_type": path_type,
                "season_number": metadata.get("season"),
                "episode_number": metadata.get("episode"),
                "file_size": metadata.get("file_size"),
                "file_second": metadata.get("duration"),
                "file_container": metadata.get("container"),
                "file_resolution": metadata.get("quality_tags"),  # 使用 quality_tags 作为分辨率
                "content_hash": metadata.get("content_hash"),
            }
        ]

        # 如果 video_library_id 为 0 或 None，自动创建或获取默认媒体库
        if not video_library_id:
            with self.db.session_scope() as session:
                library_name = default_tv_library if video_type == VideoType.TV else default_movie_library
                library_role = "tv" if video_type == VideoType.TV else "movie"
                library = self.get_or_create_library(session, library_name, library_role)
                video_library_id = library.id
                logger.info(f"使用默认媒体库: {library_name} (ID: {video_library_id})")

        if video_type == VideoType.TV:
            # 构建季和集信息
            # 使用 TMDB 返回的季信息（包含季海报）
            seasons_info = metadata.get("seasons_info", [])
            current_season = metadata.get("season", 1)
            current_episode = metadata.get("episode", 1)

            # 确保 current_season 是整数
            try:
                current_season = int(current_season) if current_season is not None else 1
            except (ValueError, TypeError):
                current_season = 1

            logger.info(f"处理季信息: current_season={current_season}, seasons_info={seasons_info}")

            # 查找当前季的信息
            current_season_info = None
            for s in seasons_info:
                s_num = s.get("season_number")
                # 确保 s_num 也是整数进行比较
                try:
                    s_num = int(s_num) if s_num is not None else 0
                except (ValueError, TypeError):
                    s_num = 0
                if s_num == current_season:
                    current_season_info = s
                    logger.info(f"找到当前季信息: {s}")
                    break

            # 构建季数据
            season_poster = None
            if current_season_info:
                season_poster = current_season_info.get("poster_path")
                logger.info(f"季海报路径: {season_poster}")
            else:
                logger.warning(f"未找到季 {current_season} 的信息")

            tmdb_data["seasons"] = [
                {
                    "season_number": current_season,
                    "poster": season_poster,
                    "episodes": [
                        {
                            "episode_number": current_episode,
                            "title": metadata.get("episode_title"),
                            "description": metadata.get("episode_overview"),
                            "runtime": metadata.get("runtime"),
                            "still": metadata.get("still_path"),
                            "date_air": metadata.get("air_date"),
                        }
                    ],
                }
            ]
            return self.import_tv_show(tmdb_data, video_library_id, media_files)
        else:
            return self.import_movie(tmdb_data, video_library_id, media_files)

    def import_by_path(
        self,
        folder_parts: List[str],
        media_url: str,
        quality_tags: Optional[str] = None,
        file_size: Optional[int] = None,
        season: Optional[int] = None,
        episode: Optional[int] = None,
        path_type: str = PathType.URL,
        tmdb_client: Any = None,
        content_hash: Optional[str] = None,
    ) -> Optional[VideoList]:
        """
        按路径结构入库（与 ImportMedia.ts 逻辑一致）

        folder_parts 示例:
          TV:  ['TV Shows', '日韩剧', 'Title (2026) {tmdbid=295509}', 'Season 01']
          Movie: ['Movies', 'Title (2026) {tmdbid=295509}']

        解析逻辑:
          parts[0] → 判断 TV/Movie
          找到匹配 Title (Year) {tmdbid=xxx} 的层级 → 提取 title, year, tmdbId
          其前一层 → categoryName → library

        tmdb_client: TMDB API 客户端，提供后补写富信息（description/poster/people 等）
        """
        if not folder_parts or len(folder_parts) < 1:
            logger.warning(f"folder_parts 为空，无法入库")
            return None

        first_part = folder_parts[0].lower()
        is_tv = first_part.startswith('tv') or first_part == 'anime'
        video_type = VideoType.TV if is_tv else VideoType.MOVIE

        folder_idx = None
        for i, part in enumerate(folder_parts):
            if self._FOLDER_REGEX.match(part):
                folder_idx = i
                break

        if folder_idx is None:
            logger.warning(f"folder_parts 中未找到 Title [(Year)] {{tmdbid=xxx}} 格式: {folder_parts}")
            return None

        match = self._FOLDER_REGEX.match(folder_parts[folder_idx])
        title = match.group(1).strip()
        year = match.group(2) or ""
        tmdb_id = match.group(3)

        if folder_idx > 0:
            category_name = folder_parts[folder_idx - 1]
        else:
            category_name = "电视剧" if is_tv else "电影"

        # 预取 season number（TMDB 预取需要，纯运算无事务）
        if is_tv:
            season_num = season if season is not None else 1
            for part in folder_parts:
                season_match = re.match(r'Season (\d+)', part, re.IGNORECASE)
                if season_match:
                    season_num = int(season_match.group(1))
                    break
        else:
            season_num = None

        # ===== TMDB 预取 (无事务, 纯 HTTP) =====
        tmdb_list_details = None
        tmdb_season_details = None
        tmdb_episode_data = None

        if tmdb_client:
            try:
                tmdb_type = 'tv' if video_type == VideoType.TV else 'movie'
                if tmdb_type == 'tv':
                    tmdb_list_details = tmdb_client.get_tv_details(int(tmdb_id))
                else:
                    tmdb_list_details = tmdb_client.get_movie_details(int(tmdb_id))

                if is_tv and tmdb_list_details:
                    tmdb_season_details = tmdb_client.get_season_details(int(tmdb_id), season_num)
                    if episode is not None and tmdb_season_details:
                        for ep in (tmdb_season_details.get('episodes') or []):
                            if ep.get('episode_number') == episode:
                                tmdb_episode_data = ep
                                break
            except Exception as e:
                logger.warning(f"TMDB 预取失败 (将在事务内跳过富信息): {e}")

        # 目录名缺年份（renamer 年份未知时不会生成 (Year)）时用 TMDB 日期补回
        if not year and tmdb_list_details:
            date_str = (
                tmdb_list_details.get("first_air_date")
                or tmdb_list_details.get("release_date")
                or ""
            )
            year_match = re.match(r"(\d{4})", str(date_str))
            if year_match:
                year = year_match.group(1)

        # ===== 数据库操作 (短事务, 无 HTTP) =====
        with self.db.session_scope() as session:
            library = self.get_or_create_library(session, category_name, "public")
            video_library_id = library.id
            logger.info(f"使用媒体库: {category_name} (ID: {video_library_id})")

            video_list = self.get_video_by_tmdb_id(session, tmdb_id, video_type)
            if video_list is None:
                video_list = self.create_video_list(
                    session=session,
                    video_library_id=video_library_id,
                    video_type=video_type,
                    title=title,
                    date_air=f"{year}-01-01" if year else None,
                    tmdb_id=tmdb_id,
                )
                logger.info(f"创建 video_list: {title} (tmdb_id={tmdb_id})")

                if tmdb_list_details:
                    self._enrich_video_list_from_tmdb(session, video_list, tmdb_list_details)
            else:
                logger.info(f"video_list 已存在: {title} (tmdb_id={tmdb_id}, id={video_list.id})")

                if tmdb_list_details and (not video_list.description or not video_list.peoples):
                    self._enrich_video_list_from_tmdb(session, video_list, tmdb_list_details)
                elif tmdb_list_details:
                    # 已有条目也同步分类/标签/合集/评分，避免历史入库缺少这些信息
                    try:
                        self._apply_tmdb_taxonomy(
                            session, video_list, tmdb_list_details, collection_complete=True
                        )
                    except Exception as e:
                        logger.warning(
                            f"TMDB 分类/标签写入失败 (video_list id={video_list.id}): {e}"
                        )

            if is_tv:
                season_obj = self.get_season(session, video_list.id, season_num)
                if season_obj is None:
                    season_obj = self.create_season(
                        session=session,
                        video_list_id=video_list.id,
                        season_number=season_num,
                        title=f"第 {season_num} 季",
                    )

                    if tmdb_season_details:
                        self._enrich_season_from_tmdb(session, season_obj, tmdb_season_details)
                else:
                    if tmdb_season_details and not season_obj.description:
                        self._enrich_season_from_tmdb(session, season_obj, tmdb_season_details)

                episode_id = None
                if episode is not None:
                    episode_obj = self.get_episode(session, season_obj.id, episode)
                    if episode_obj is None:
                        episode_obj = self.create_episode(
                            session=session,
                            video_list_id=video_list.id,
                            video_season_id=season_obj.id,
                            episode_number=episode,
                            title=f"第 {episode} 集",
                            date_air=f"{year}-01-01",
                        )

                        if tmdb_episode_data:
                            self._enrich_episode_from_tmdb(session, episode_obj, tmdb_episode_data)
                    else:
                        if tmdb_episode_data and not episode_obj.description:
                            self._enrich_episode_from_tmdb(session, episode_obj, tmdb_episode_data)
                    episode_id = episode_obj.id

                media_row = self.create_media_healing(
                    session=session,
                    name=quality_tags or "Original",
                    path_url=media_url,
                    path_type=path_type,
                    video_list_id=video_list.id,
                    video_season_id=season_obj.id,
                    video_episode_id=episode_id,
                    file_size=file_size,
                    status="complete",
                    content_hash=content_hash,
                )
                if media_row is None:
                    session.expunge(video_list)
                    return video_list
            else:
                media_row = self.create_media_healing(
                    session=session,
                    name=quality_tags or "Original",
                    path_url=media_url,
                    path_type=path_type,
                    video_list_id=video_list.id,
                    file_size=file_size,
                    status="complete",
                    content_hash=content_hash,
                )
                if media_row is None:
                    session.expunge(video_list)
                    return video_list

            session.expunge(video_list)
            return video_list

    # ============================================================
    # 查询方法
    # ============================================================

    def search_video(
        self, session: Session, keyword: str, limit: int = 20
    ) -> List[VideoList]:
        """
        搜索视频

        Args:
            session: 数据库会话
            keyword: 关键词
            limit: 返回数量限制

        Returns:
            VideoList 列表
        """
        return (
            session.query(VideoList)
            .filter(
                and_(
                    VideoList.title.like(f"%{keyword}%"),
                    VideoList.deleted_at.is_(None),
                )
            )
            .limit(limit)
            .all()
        )

    def get_video_detail(
        self, session: Session, video_id: int
    ) -> Optional[Dict[str, Any]]:
        """
        获取视频详情（包含季、集、媒体信息）

        Args:
            session: 数据库会话
            video_id: 视频ID

        Returns:
            视频详情字典
        """
        video_list = session.query(VideoList).filter(
            and_(VideoList.id == video_id, VideoList.deleted_at.is_(None))
        ).first()

        if not video_list:
            return None

        result = {
            "id": video_list.id,
            "title": video_list.title,
            "origin_title": video_list.origin_title,
            "description": video_list.description,
            "video_type": video_list.video_type,
            "date_air": video_list.date_air,
            "runtime": video_list.runtime,
            "tmdb_id": video_list.tmdb_id,
            "genres": video_list.genres,
        }

        if video_list.video_type == VideoType.TV:
            seasons = []
            for season in video_list.seasons:
                if season.deleted_at:
                    continue
                episodes = []
                for episode in season.episodes:
                    if episode.deleted_at:
                        continue
                    episodes.append(
                        {
                            "id": episode.id,
                            "episode_number": episode.episode_number,
                            "title": episode.title,
                            "runtime": episode.runtime,
                        }
                    )
                seasons.append(
                    {
                        "id": season.id,
                        "season_number": season.season_number,
                        "title": season.title,
                        "episodes": episodes,
                    }
                )
            result["seasons"] = seasons

        return result
