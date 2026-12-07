"""
种子相关 API 路由
"""

from typing import Optional
from fastapi import Request, Query, HTTPException, status

from app.models import DownloadRequest, AutoDeleteToggleRequest
from app.core.pilot_config_store import load_pilot_config, save_auto_delete_enabled
from app.core.torrent import fetch_all_free_torrents
from app.services.pilot_history import record_tracked_free_torrent
from app.services.pushplus import is_free_discount
from app.services.qbittorrent import (
    download_torrent_file, qb_login, qb_add_torrent_file, qb_find_torrent_by_mteam_id
)
from app.constants import QB_TAG_SONAR
from app.config import QBITTORRENT_URL, QBITTORRENT_USER, QBITTORRENT_PASSWORD, logger
from app.utils import calculate_remaining_time, parse_datetime
import app.state as state


async def api_torrents(
    discount: Optional[str] = Query(None, description="筛选优惠类型: FREE, _2X_FREE"),
    min_size: Optional[int] = Query(None, description="最小大小(字节)"),
    max_size: Optional[int] = Query(None, description="最大大小(字节)"),
    category: Optional[str] = Query(None, description="类别ID"),
    mode: Optional[str] = Query(None, description="频道: normal, adult")
):
    """API 接口返回 JSON 数据，支持筛选"""
    torrents = state.cached_data.get("torrents", [])

    if discount:
        torrents = [t for t in torrents if t["discount"] == discount]
    if min_size is not None:
        torrents = [t for t in torrents if t["size"] >= min_size]
    if max_size is not None:
        torrents = [t for t in torrents if t["size"] <= max_size]
    if category:
        torrents = [t for t in torrents if str(t["category"]) == category]
    if mode:
        torrents = [t for t in torrents if t["mode"] == mode]

    return {
        **state.cached_data,
        "torrents": torrents,
        "filtered_count": len(torrents)
    }


async def api_refresh(request: Request, check_rate_limit_func):
    """手动触发刷新"""
    # Rate limiting
    client_ip = request.client.host if request.client else "unknown"
    if not check_rate_limit_func(client_ip):
        raise HTTPException(status_code=429, detail="Too many requests. Please wait.")

    result = await fetch_all_free_torrents()
    error = result.get("error") or result.get("free_refresh_backoff_reason")
    if error or result.get("free_refresh_backoff_until"):
        raise HTTPException(status_code=502, detail=error or "Refresh backoff active")
    return {"status": "ok", "message": "刷新完成"}


def _cached_sonar_offer(torrent_id: str) -> tuple[Optional[str], Optional[str]]:
    torrent = next(
        (row for row in state.cached_data.get("torrents", []) if str(row.get("id")) == torrent_id),
        {},
    )
    discount = torrent.get("discount")
    deadline = torrent.get("discount_end_time")
    for group in ("leeching", "seeding"):
        row = state.user_torrent_status.get(group, {}).get(torrent_id, {})
        status = (row.get("torrent") or {}).get("status") or {}
        cached_discount = status.get("discount")
        if cached_discount and not is_free_discount(cached_discount):
            return cached_discount, None
        discount = discount or cached_discount
        if "discount_end_time" not in torrent and deadline is None:
            deadline = status.get("discountEndTime")
    return discount, deadline


def _sonar_offer_error(discount: Optional[str], deadline: Optional[str]) -> Optional[dict]:
    if discount and not is_free_discount(discount):
        return {"success": False, "error": "torrent_not_free", "message": "该种子已不再免费"}
    if calculate_remaining_time(parse_datetime(deadline))["status"] == "expired":
        return {"success": False, "error": "free_offer_expired", "message": "该种子的免费优惠已到期"}
    return None


async def api_download_torrent(request: Request, data: DownloadRequest, check_rate_limit_func):
    """从 Free Hunter 下载种子到 qBittorrent (标签: 免费做种)"""
    # Rate limiting
    client_ip = request.client.host if request.client else "unknown"
    if not check_rate_limit_func(client_ip):
        raise HTTPException(status_code=429, detail="Too many requests")

    # 检查 qBittorrent 配置
    if not QBITTORRENT_URL or not QBITTORRENT_USER or not QBITTORRENT_PASSWORD:
        return {"success": False, "error": "qb_not_configured", "message": "qBittorrent 未配置"}

    # 1. 先登录 qBittorrent
    sid = await qb_login()
    if not sid:
        return {"success": False, "error": "qb_connection_failed", "message": "qBittorrent 连接失败"}

    # 2. 检查种子是否已存在 (避免重复消耗 M-Team API)
    existing_hash = await qb_find_torrent_by_mteam_id(data.id, sid)
    if existing_hash:
        logger.info(f"种子 {data.id} 已在 qBittorrent 中 (hash={existing_hash})，跳过下载")
        return {"success": True, "message": "种子已在下载队列中 (跳过重复下载)"}

    error = _sonar_offer_error(*_cached_sonar_offer(data.id))
    if error:
        return error

    # 3. 服务器端下载 .torrent 文件（避免 qBittorrent 无法访问 M-Team 的问题）
    torrent_content = await download_torrent_file(data.id)
    if not torrent_content:
        return {"success": False, "error": "download_link_failed", "message": "获取种子文件失败"}

    # 4. 添加种子文件 (使用"声呐做种"标签，落到 PILOT farm 路径，并保存非授权 M-Team ID 标签以避免后续 tracker 扫描)
    savepath = load_pilot_config().download.save_path
    discount, deadline = _cached_sonar_offer(data.id)
    error = _sonar_offer_error(discount, deadline)
    if error:
        return error
    success = await qb_add_torrent_file(
        torrent_content,
        sid,
        tag=QB_TAG_SONAR,
        savepath=savepath,
        mteam_id=data.id,
    )

    if success:
        if is_free_discount(discount) or deadline:
            record_tracked_free_torrent(data.id, deadline)
        return {"success": True, "message": "已添加到下载队列"}
    else:
        return {"success": False, "error": "add_torrent_failed", "message": "添加种子失败"}


async def api_auto_delete_toggle(request: Request, data: AutoDeleteToggleRequest, check_rate_limit_func):
    """设置自动删除功能状态（幂等）"""
    # Rate limiting
    client_ip = request.client.host if request.client else "unknown"
    if not check_rate_limit_func(client_ip):
        raise HTTPException(status_code=429, detail="Too many requests. Please wait.")

    previous = state.auto_delete_enabled
    try:
        save_auto_delete_enabled(data.enabled)
    except OSError:
        logger.exception("保存自动删除设置失败")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to save auto-delete setting",
        ) from None
    state.auto_delete_enabled = data.enabled

    if previous != state.auto_delete_enabled:
        logger.info(f"自动删除功能已{'启用' if state.auto_delete_enabled else '禁用'}")
    else:
        logger.info(f"自动删除功能保持{'启用' if state.auto_delete_enabled else '禁用'}（幂等请求）")

    return {
        "success": True,
        "enabled": state.auto_delete_enabled,
        "message": f"自动删除已{'启用' if state.auto_delete_enabled else '禁用'}"
    }


async def api_auto_delete_status():
    """获取自动删除功能状态"""
    return {
        "enabled": state.auto_delete_enabled,
        "qbittorrent_configured": bool(QBITTORRENT_URL and QBITTORRENT_USER and QBITTORRENT_PASSWORD)
    }


async def api_categories():
    """获取类别列表"""
    return {"categories": state.cached_data.get("categories", [])}
