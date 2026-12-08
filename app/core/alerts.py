"""
紧急报警与自动删除逻辑
"""

import asyncio
import math
from typing import List, Dict, Optional, Tuple

from app.config import ALERT_THRESHOLD_MINUTES, PUSHPLUS_TOKEN, QBITTORRENT_URL, logger
from app.constants import QB_TAG_RADAR, QB_TAG_SONAR
from app.services.pilot_history import get_tracked_free_torrents, record_tracked_free_torrent
from app.services.pushplus import is_free_discount, can_send_alert, send_pushplus_alert
from app.services.qbittorrent import (
    QBQueryError,
    _resolve_mteam_id_for_torrent,
    _split_qb_tags,
    qb_login,
    qb_find_torrent_by_mteam_id,
    qb_delete_torrent,
    qb_get_torrents,
)
from app.utils import parse_datetime, calculate_remaining_time
import app.state as state


LEECHING_STATES = (
    "downloading", "stalledDL", "metaDL", "pausedDL",
    "queuedDL", "forcedDL", "checkingDL", "stoppedDL", "allocating", "forcedMetaDL",
)
COMPLETED_STATES = (
    "uploading", "stalledUP", "forcedUP", "queuedUP", "pausedUP", "stoppedUP", "checkingUP",
)
# 免费下车自动删除仅作用于「自动做种」类种子（声呐做种 / PILOT）。
# 「雷达下载」是用户主动搜索想看的资源，掉免费也不应自动删除，故排除在外。
AUTO_DELETE_TAGS = {QB_TAG_SONAR, "PILOT"}


def _build_cached_leeching_candidates() -> Dict[str, Dict]:
    """
    Build monitoring candidates from hourly M-Team leeching cache.

    This remains as a fallback source. Real-time qB candidates (if available)
    will overwrite same-id records with fresher progress/hash data.
    """
    candidates: Dict[str, Dict] = {}

    for torrent_id, leeching_info in state.user_torrent_status.get("leeching", {}).items():
        try:
            peer_info = leeching_info.get("peer") or {}
            torrent_data = leeching_info.get("torrent") or {}
            downloaded = int(peer_info.get("downloaded", 0) or 0)
            total_size = int(torrent_data.get("size", 0) or 0)

            progress = min((downloaded / total_size) * 100, 100.0) if total_size > 0 else 0.0
            if progress >= 100:
                continue

            status_info = torrent_data.get("status") or {}
            candidate = {
                "torrent_name": torrent_data.get("name", "未知种子"),
                "progress": progress,
                "current_discount": status_info.get("discount", ""),
                "qb_hash": None,
            }
            if "discountEndTime" in status_info:
                candidate["discount_end_time"] = status_info["discountEndTime"]
            candidates[str(torrent_id)] = candidate
        except (ValueError, TypeError, KeyError) as e:
            logger.debug(f"解析种子 {torrent_id} 信息失败: {e}")
            continue

    return candidates


def _qb_progress(task: Dict) -> Optional[float]:
    value = task.get("progress")
    if isinstance(value, bool):
        return None
    try:
        progress = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return progress if math.isfinite(progress) and progress >= 0 else None


def _has_auto_delete_tags(task: Dict) -> bool:
    tags = _split_qb_tags(task.get("tags", ""))
    return bool(tags.intersection(AUTO_DELETE_TAGS)) and QB_TAG_RADAR not in tags


async def _build_live_qb_leeching_candidates(
    has_cached_candidates: bool = False,
) -> Tuple[Dict[str, Dict], set[str], Optional[str]]:
    """
    Build monitoring candidates from qBittorrent downloading tasks.

    This closes the monitoring blind window without increasing M-Team API calls.
    """
    if not QBITTORRENT_URL:
        return {}, set(), None

    sid = await qb_login()
    if not sid:
        return {}, set(), None

    candidates: Dict[str, Dict] = {}
    completed_ids: set[str] = set()
    tasks = await qb_get_torrents(sid)

    for task in tasks:
        if not isinstance(task, dict) or not task.get("hash"):
            continue
        state_name = task.get("state", "")
        progress = _qb_progress(task)
        completed = state_name in COMPLETED_STATES or (progress is not None and progress >= 1)
        managed = _has_auto_delete_tags(task)
        if completed:
            if has_cached_candidates:
                torrent_id = await _resolve_mteam_id_for_torrent(task, sid)
                if torrent_id:
                    completed_ids.add(str(torrent_id))
            continue
        if progress is None or state_name not in LEECHING_STATES or not managed:
            continue

        torrent_id = await _resolve_mteam_id_for_torrent(task, sid)
        if not torrent_id:
            continue

        candidates[str(torrent_id)] = {
            "torrent_name": task.get("name", "未知种子"),
            "progress": progress * 100,
            "qb_hash": task["hash"],
        }

    return candidates, completed_ids, sid


def _build_deletion_message(
    deleted_successfully: bool,
    login_success: bool,
    torrent_found: bool,
) -> str:
    """Generate unified deletion-status message for notifications."""
    if deleted_successfully:
        return "🗑️ <span style='color:green;'><b>已触发自动删除，安全下车。</b></span>"
    if not state.auto_delete_enabled:
        return "⚠️ <span style='color:orange;'>自动删除未开启，建议立即手动检查！</span>"
    if not login_success:
        return "🚫 <span style='color:red;'>客户端登录失败，无法执行删除。</span>"
    if not torrent_found:
        return "❓ <span style='color:gray;'>未在客户端找到该种子。</span>"
    return "⚠️ <span style='color:red;'><b>自动删除失败，请务必手动处理！</b></span>"


async def _try_auto_delete(
    torrent_id: str,
    reason_label: str,
    sid: Optional[str],
    preferred_hash: Optional[str] = None,
) -> Tuple[Optional[bool], bool, bool, Optional[str]]:
    """
    Attempt auto-delete once and return status tuple:
    (deleted_successfully, torrent_found, login_success, sid)
    A None result suppresses notification when the final safety check vetoes deletion.
    """
    if not state.auto_delete_enabled or not QBITTORRENT_URL:
        return False, False, False, sid

    if not sid:
        sid = await qb_login()
        if not sid:
            logger.warning("qBittorrent 登录失败，无法执行自动删除")
            return False, False, False, sid

    login_success = True
    torrent_hash = preferred_hash
    torrent_found = False

    if not torrent_hash:
        torrent_hash = await qb_find_torrent_by_mteam_id(
            torrent_id,
            sid,
            managed_only=True,
            allowed_tags=AUTO_DELETE_TAGS,
            excluded_tags={QB_TAG_RADAR},
        )

    if torrent_hash:
        torrent_found = True
        try:
            tasks = await qb_get_torrents(sid, strict=True, torrent_hash=torrent_hash)
        except QBQueryError as exc:
            logger.warning(f"qBittorrent 复核查询失败，暂不删除种子 {torrent_id}（{reason_label}）: {exc}")
            return False, torrent_found, login_success, sid
        task = next(
            (row for row in tasks if isinstance(row, dict) and row.get("hash") == torrent_hash),
            None,
        )
        progress = _qb_progress(task) if task is not None else None
        if (
            task is None
            or progress is None
            or progress >= 1
            or task.get("state") not in LEECHING_STATES
            or not _has_auto_delete_tags(task)
        ):
            logger.info(f"跳过自动删除种子 {torrent_id}：qBittorrent 复核未确认仍为托管下载任务")
            return None, torrent_found, login_success, sid
        if not state.auto_delete_enabled:
            return False, torrent_found, login_success, sid
        deleted_successfully = await qb_delete_torrent(torrent_hash, sid, delete_files=True)
        if deleted_successfully:
            logger.info(f"成功自动删除种子 {torrent_id}（{reason_label}）")
        else:
            logger.warning(f"自动删除种子 {torrent_id} 失败（{reason_label}）")
        return deleted_successfully, torrent_found, login_success, sid

    logger.info(f"未在 qBittorrent 中找到种子 {torrent_id}，无需删除")
    return False, torrent_found, login_success, sid


async def check_emergency_alerts(
    torrents: List[Dict],
    *,
    expiry_only: bool = False,
    current_free_membership_complete: bool = True,
) -> None:
    """
    检查紧急情况并执行自动删除/发送报警

    情况 A：免费即将到期且未下载完（剩余时间 < ALERT_THRESHOLD_MINUTES）
    情况 B：确认优惠变为收费，或已知免费种子从完整免费列表移除
    注意：自动删除功能独立于 PushPlus，即使未配置 PUSHPLUS_TOKEN 也会执行删除
    """
    # 如果既没有启用自动删除，也没有配置推送，则跳过
    if not state.auto_delete_enabled and not PUSHPLUS_TOKEN:
        # 仍然需要更新历史免费记录（用于变节检测）；expiry_only 使用旧缓存，
        # 不能影响变节检测状态。
        if not expiry_only:
            for torrent in torrents:
                if is_free_discount(torrent.get("discount")):
                    state.known_free_torrent_ids.add(str(torrent["id"]))
        return

    alerts_to_send = []
    membership_complete = current_free_membership_complete and not expiry_only

    # 第一步：更新历史免费记录并构建当前免费映射
    current_free_map = {str(t["id"]): t for t in torrents}
    if not expiry_only:
        for torrent in torrents:
            if is_free_discount(torrent.get("discount")):
                state.known_free_torrent_ids.add(str(torrent["id"]))

    # 第二步：收集监控目标（缓存 + qB 实时）
    monitoring_targets = _build_cached_leeching_candidates()
    qb_targets, completed_ids, qb_sid = await _build_live_qb_leeching_candidates(bool(monitoring_targets))
    for torrent_id, qb_target in qb_targets.items():
        monitoring_targets.setdefault(torrent_id, {}).update(qb_target)
    for torrent_id in completed_ids:
        monitoring_targets.pop(torrent_id, None)

    tracked_free = get_tracked_free_torrents() if monitoring_targets else {}
    for torrent_id, target in monitoring_targets.items():
        progress = target["progress"]
        torrent_name = target.get("torrent_name", "未知种子")
        free_meta = current_free_map.get(torrent_id, {})
        cached_discount = target.get("current_discount")
        current_discount = free_meta.get("discount") or cached_discount
        was_tracked = torrent_id in tracked_free
        known_free = was_tracked or torrent_id in state.known_free_torrent_ids
        explicit_discount = current_discount
        if (expiry_only or not free_meta) and cached_discount and not is_free_discount(cached_discount):
            explicit_discount = cached_discount
        explicitly_paid = bool(explicit_discount and not is_free_discount(explicit_discount))
        discount_changed = (
            explicitly_paid and (known_free or is_free_discount(current_discount))
        ) or (known_free and membership_complete and not free_meta)
        qb_hash = target.get("qb_hash")
        if was_tracked and not current_discount:
            current_discount = "FREE"

        # 明确的空截止时间表示长期免费；缺少字段时才回退到旧记录。
        deadline = {}
        if is_free_discount(cached_discount):
            deadline = target
        if is_free_discount(free_meta.get("discount")) and free_meta.get(
            "discount_end_time_present", "discount_end_time" in free_meta
        ):
            deadline = free_meta
        previous_end = tracked_free.get(torrent_id)
        discount_end_time_str = deadline.get("discount_end_time", previous_end)
        if qb_hash and not discount_changed and is_free_discount(current_discount):
            if not was_tracked or discount_end_time_str != previous_end:
                record_tracked_free_torrent(torrent_id, discount_end_time_str)

        # 情况 A：免费即将到期且未下载完（剩余时间 < ALERT_THRESHOLD_MINUTES 时自动删除）
        can_check_expiry = bool(free_meta) or not membership_complete
        if can_check_expiry and not discount_changed and is_free_discount(current_discount) and discount_end_time_str:
            discount_end_time = parse_datetime(discount_end_time_str)
            if not discount_end_time:
                logger.warning(
                    f"无法解析种子 {torrent_id} 的免费截止时间 {discount_end_time_str!r}，跳过到期判断"
                )
            else:
                remaining = calculate_remaining_time(discount_end_time)
                remaining_minutes = remaining["hours"] * 60

                if remaining_minutes < ALERT_THRESHOLD_MINUTES:
                    logger.info(
                        f"触发免费即将到期检查: {torrent_id} ({torrent_name[:50]}...) "
                        f"auto_delete={'on' if state.auto_delete_enabled else 'off'}"
                    )
                    deleted_successfully, torrent_found, login_success, qb_sid = await _try_auto_delete(
                        torrent_id=torrent_id,
                        reason_label="免费即将到期",
                        sid=qb_sid,
                        preferred_hash=qb_hash,
                    )

                    if deleted_successfully is not None and PUSHPLUS_TOKEN and can_send_alert(torrent_id, "expiring"):
                        deletion_message = _build_deletion_message(
                            deleted_successfully=deleted_successfully,
                            login_success=login_success,
                            torrent_found=torrent_found,
                        )

                        alerts_to_send.append({
                            "type": "expiring",
                            "title": "MT免费即将结束",
                            "content": (
                                f"<h3>⚠️ 免费即将结束 ({remaining['display']})</h3>"
                                f"<p><b>{torrent_name}</b></p>"
                                f"📉 进度: <b style='color:orange;'>{progress:.1f}%</b><br>"
                                f"⏱️ 剩余: <b style='color:red;'>{remaining['display']}</b><br>"
                                f"🏷️ 优惠: {current_discount}<br>"
                                f"<hr>"
                                f"{deletion_message}"
                            )
                        })

        # 情况 B：免费突然失效（变节检测）
        if discount_changed:
            logger.info(
                f"触发免费变收费检查: {torrent_id} ({torrent_name[:50]}...) "
                f"auto_delete={'on' if state.auto_delete_enabled else 'off'}"
            )
            deleted_successfully, torrent_found, login_success, qb_sid = await _try_auto_delete(
                torrent_id=torrent_id,
                reason_label="免费变收费",
                sid=qb_sid,
                preferred_hash=qb_hash,
            )

            if deleted_successfully is not None and PUSHPLUS_TOKEN and can_send_alert(torrent_id, "changed"):
                status_message = f"当前优惠为 {explicit_discount}" if explicitly_paid else "已从免费列表移除"
                deletion_message = _build_deletion_message(
                    deleted_successfully=deleted_successfully,
                    login_success=login_success,
                    torrent_found=torrent_found,
                )

                alerts_to_send.append({
                    "type": "changed",
                    "title": "MT免费优惠已失效",
                    "content": (
                        f"<h3>🚨 免费优惠已失效</h3>"
                        f"<p><b>{torrent_name}</b></p>"
                        f"📉 进度: <b style='color:orange;'>{progress:.1f}%</b><br>"
                        f"❌ 状态: <b style='color:red;'>{status_message}</b><br>"
                        f"<hr>"
                        f"{deletion_message}"
                    )
                })

    # 发送报警（仅当配置了 PUSHPLUS_TOKEN）
    if PUSHPLUS_TOKEN:
        for alert in alerts_to_send:
            await send_pushplus_alert(alert["title"], alert["content"])
            await asyncio.sleep(1)  # 避免推送太快
