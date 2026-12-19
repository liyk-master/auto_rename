"""影视手动订阅管理 API（参考 MoviePilot 订阅交互，支持 TMDB 搜索、站点预检、直传与国产剧洗码）"""

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import require_admin
from ..services.state import get_state_manager
from ...core.rss_picker import RssPickerService, get_rss_picker, set_rss_picker

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_admin)])


class SubscriptionCreateReq(BaseModel):
    tmdb_id: str = ""
    media_type: str = "tv"
    title: str
    original_title: str = ""
    english_title: str = ""
    year: str = ""
    season: int = 1
    total_episode: int = 0
    start_episode: int = 1
    poster_path: str = ""
    overview: str = ""
    origin_country: str = ""
    original_language: str = ""
    keywords: str = ""
    include_regex: str = ""
    exclude_regex: str = ""
    free_only: bool = False
    immediate_upload: bool = True
    wash_mode: str = "auto"  # auto | force | none
    skip_emya_dup: bool = False
    run_now: bool = True


class SubscriptionUpdateReq(BaseModel):
    title: Optional[str] = None
    original_title: Optional[str] = None
    english_title: Optional[str] = None
    year: Optional[str] = None
    season: Optional[int] = None
    total_episode: Optional[int] = None
    start_episode: Optional[int] = None
    downloaded_episodes: Optional[List[int]] = None
    keywords: Optional[str] = None
    include_regex: Optional[str] = None
    exclude_regex: Optional[str] = None
    free_only: Optional[bool] = None
    immediate_upload: Optional[bool] = None
    wash_mode: Optional[str] = None
    skip_emya_dup: Optional[bool] = None
    state: Optional[str] = None  # R | S | C


def _get_service() -> RssPickerService:
    state = get_state_manager()
    config = state.get_config() or {}
    svc = get_rss_picker()
    if svc is None:
        svc = RssPickerService(config, video_handler=state.get_video_handler())
        set_rss_picker(svc)
    else:
        svc.apply_config(config)
        if svc.video_handler is None:
            svc.video_handler = state.get_video_handler()
    return svc


@router.get("/search-tmdb")
def search_tmdb(query: str = ""):
    if not query.strip():
        return {"success": True, "items": []}
    try:
        svc = _get_service()
        items = svc.search_tmdb(query.strip())
        return {"success": True, "items": items}
    except Exception as exc:
        logger.error(f"[subscriptions] TMDB 搜索失败: {exc}")
        raise HTTPException(status_code=500, detail=f"TMDB 搜索失败: {exc}")


@router.get("/tmdb-detail/{media_type}/{tmdb_id}")
def get_tmdb_detail(media_type: str, tmdb_id: int):
    try:
        svc = _get_service()
        detail = svc.get_tmdb_detail(tmdb_id, media_type)
        return {"success": True, "detail": detail}
    except Exception as exc:
        logger.error(f"[subscriptions] 获取 TMDB 详情失败: {exc}")
        raise HTTPException(status_code=500, detail=f"获取 TMDB 详情失败: {exc}")


@router.get("/search-site")
def search_site(query: str = ""):
    if not query.strip():
        return {"success": True, "items": []}
    try:
        svc = _get_service()
        items = svc.search_site_preview(query.strip())
        return {"success": True, "items": items}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error(f"[subscriptions] 站点预览搜索失败: {exc}")
        raise HTTPException(status_code=500, detail=f"站点搜索失败: {exc}")


@router.get("")
def list_subs():
    try:
        svc = _get_service()
        items = svc.list_subscriptions()
        return {"success": True, "items": items, "count": len(items)}
    except Exception as exc:
        logger.error(f"[subscriptions] 获取订阅列表失败: {exc}")
        raise HTTPException(status_code=500, detail=f"获取订阅列表失败: {exc}")


@router.post("")
def create_sub(req: SubscriptionCreateReq):
    try:
        svc = _get_service()
        payload = req.model_dump()
        run_now = bool(payload.pop("run_now", True))
        sub = svc.create_subscription(payload)
        search_res: Optional[Dict[str, Any]] = None
        if run_now and sub:
            try:
                search_res = svc.run_subscription_search(sub_id=sub["id"])
                sub = svc.get_subscription(sub["id"]) or sub
            except Exception as se:
                logger.warning(f"[subscriptions] 新建订阅立即搜种异常: {se}")
        return {"success": True, "item": sub, "search_result": search_res}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error(f"[subscriptions] 创建订阅失败: {exc}")
        raise HTTPException(status_code=500, detail=f"创建订阅失败: {exc}")


@router.put("/{sub_id}")
def update_sub(sub_id: int, req: SubscriptionUpdateReq):
    try:
        svc = _get_service()
        updated = svc.update_subscription(sub_id, req.model_dump(exclude_none=True))
        if not updated:
            raise HTTPException(status_code=404, detail="订阅不存在")
        return {"success": True, "item": updated}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"[subscriptions] 更新订阅失败: {exc}")
        raise HTTPException(status_code=500, detail=f"更新订阅失败: {exc}")


@router.delete("/{sub_id}")
def delete_sub(sub_id: int):
    try:
        svc = _get_service()
        ok = svc.delete_subscription(sub_id)
        if not ok:
            raise HTTPException(status_code=404, detail="订阅不存在")
        return {"success": True, "message": "已取消订阅"}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"[subscriptions] 删除订阅失败: {exc}")
        raise HTTPException(status_code=500, detail=f"删除订阅失败: {exc}")


@router.get("/{sub_id}/hits")
def get_sub_hits(sub_id: int):
    try:
        svc = _get_service()
        hits = svc.get_subscription_hits(sub_id)
        return {"success": True, "items": hits}
    except Exception as exc:
        logger.error(f"[subscriptions] 获取订阅命中记录失败: {exc}")
        raise HTTPException(status_code=500, detail=f"获取命中记录失败: {exc}")


@router.post("/search-all")
def search_all_subs():
    try:
        svc = _get_service()
        res = svc.run_subscription_search(sub_id=None)
        return {"success": True, "result": res}
    except Exception as exc:
        logger.error(f"[subscriptions] 全局订阅搜种失败: {exc}")
        raise HTTPException(status_code=500, detail=f"搜索失败: {exc}")


@router.post("/{sub_id}/search")
def search_one_sub(sub_id: int):
    try:
        svc = _get_service()
        sub = svc.get_subscription(sub_id)
        if not sub:
            raise HTTPException(status_code=404, detail="订阅不存在")
        res = svc.run_subscription_search(sub_id=sub_id)
        updated = svc.get_subscription(sub_id) or sub
        return {"success": True, "result": res, "item": updated}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"[subscriptions] 单项订阅搜种失败: {exc}")
        raise HTTPException(status_code=500, detail=f"搜索失败: {exc}")
