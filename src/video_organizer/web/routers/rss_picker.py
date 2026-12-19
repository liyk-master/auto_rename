"""RSS 订阅与 100G 对比延迟秒传池 API"""

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth import require_admin
from ..services.state import get_state_manager
from ...core.rss_picker import RssPickerService, get_rss_picker, set_rss_picker

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_admin)])


class ActionRequest(BaseModel):
    action: str  # wake | eliminate | set_winner


class ConfigUpdateReq(BaseModel):
    enabled: Optional[bool] = None
    dry_run: Optional[bool] = None
    poll_interval_min: Optional[int] = None
    pages: Optional[int] = None
    pre_compare_wait_hours: Optional[float] = None
    compare_window_hours: Optional[float] = None
    max_torrent_size_gb: Optional[float] = None
    max_tv_size_gb: Optional[float] = None
    max_movie_webdl_gb: Optional[float] = None
    exclude_bad_formats: Optional[bool] = None
    min_free_left_hours: Optional[float] = None
    max_partial_pack_gb: Optional[float] = None
    solo_excluded_delay_hours: Optional[float] = None
    min_seeders: Optional[int] = None
    exclude_groups: Optional[str] = None
    pool_cap_gb: Optional[float] = None
    disk_reserve_gb: Optional[float] = None
    daily_download_budget_gb: Optional[float] = None
    domestic_prefer: Optional[str] = None
    domestic_delay_hours: Optional[float] = None
    foreign_delay_hours: Optional[float] = None
    rapid_probe_interval_hours: Optional[float] = None
    rapid_pressure_max_probes: Optional[int] = None
    pool_high_watermark_pct: Optional[float] = None
    min_rapid_wait_hours: Optional[float] = None
    comparing_pool_max_pct: Optional[float] = None
    min_seed_hours: Optional[float] = None
    foreign_hot_min_snatched: Optional[int] = None
    foreign_hot_delay_hours: Optional[float] = None
    pending_expire_hours: Optional[float] = None
    emya_dedup_enabled: Optional[bool] = None
    emya_api_url: Optional[str] = None
    emya_api_key: Optional[str] = None
    stall_abort_hours: Optional[float] = None
    min_dl_speed_kbps: Optional[float] = None
    site_base_url: Optional[str] = None
    passkey: Optional[str] = None
    cookie: Optional[str] = None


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


@router.get("/status")
def get_status():
    try:
        svc = _get_service()
        return {"success": True, "status": svc.get_status()}
    except Exception as exc:
        logger.error(f"[rss_picker] 获取状态失败: {exc}")
        raise HTTPException(status_code=500, detail=f"获取状态失败: {exc}")


@router.get("/pool")
def get_pool():
    try:
        svc = _get_service()
        items = svc.get_pool_items()
        return {"success": True, "items": items, "count": len(items)}
    except Exception as exc:
        logger.error(f"[rss_picker] 获取缓冲池失败: {exc}")
        raise HTTPException(status_code=500, detail=f"获取缓冲池失败: {exc}")


@router.get("/candidates")
def get_candidates(verdict: str = "", search: str = "", page: int = 1, page_size: int = 25):
    try:
        svc = _get_service()
        data = svc.get_candidates(verdict=verdict, search=search, page=page, page_size=page_size)
        return {"success": True, **data}
    except Exception as exc:
        logger.error(f"[rss_picker] 获取候选列表失败: {exc}")
        raise HTTPException(status_code=500, detail=f"获取候选列表失败: {exc}")


@router.post("/run")
def run_now():
    try:
        svc = _get_service()
        return svc.run_cycle(reason="web")
    except Exception as exc:
        logger.error(f"[rss_picker] 手动运行失败: {exc}")
        raise HTTPException(status_code=500, detail=f"运行失败: {exc}")


@router.post("/action/{qb_hash}")
def pool_action(qb_hash: str, req: ActionRequest):
    try:
        svc = _get_service()
        res = svc.manual_action(qb_hash=qb_hash, action=req.action)
        if not res.get("success"):
            raise HTTPException(status_code=400, detail=res.get("message", "操作失败"))
        return res
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"[rss_picker] 手动操作失败: {exc}")
        raise HTTPException(status_code=500, detail=f"操作失败: {exc}")


@router.put("/config")
def save_rss_config(req: ConfigUpdateReq):
    try:
        state = get_state_manager()
        config = state.get_config() or {}
        config_path = state.get_config_path()
        sec = config.setdefault("rss_picker", {})

        updates = req.model_dump(exclude_none=True)
        cookie_val = updates.pop("cookie", None)
        if updates.get("emya_api_key") == "":
            updates.pop("emya_api_key", None)
        if updates.get("passkey") == "":
            updates.pop("passkey", None)
        for k, v in updates.items():
            sec[k] = v

        if config_path:
            from ...core.config_loader import update_config, load_config

            update_config(config, str(config_path))
            new_config = load_config(str(config_path))
            state.set_config(new_config, config_path)
            config = new_config
        else:
            state.set_config(config, config_path)

        svc = _get_service()
        if cookie_val is not None and cookie_val.strip():
            svc.set_cookie(cookie_val.strip())
        svc.apply_config(config)
        if svc.enabled:
            svc.start()
        else:
            svc.stop()

        return {"success": True, "message": "订阅池配置已保存并热生效", "status": svc.get_status()}
    except Exception as exc:
        logger.error(f"[rss_picker] 保存配置失败: {exc}")
        raise HTTPException(status_code=500, detail=f"保存配置失败: {exc}")
