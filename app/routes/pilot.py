"""
Pilot API endpoints (领航)
"""
import asyncio
from fastapi import APIRouter, HTTPException, status

from app.models import AutomationConfig, PilotBoostRequest, PilotBoostStatus
from app.core.pilot import has_pilot_tag, is_pilot_cleanup_candidate, pilot_manager
from app.core.pilot_schedule import PAUSED_STATES
from app.core.pilot_disk import DownloadDiskError
from app.core.pilot_config_store import save_pilot_config
from app.core.rules import RuleEngine
from app.services.qbittorrent import qb_login, qb_get_torrents, qb_get_existing_mteam_ids
from app.config import logger
import app.state as state


# Router
router = APIRouter(
    prefix="/api/pilot"
)


@router.get("/config")
async def get_config():
    """
    Get current pilot configuration

    Returns:
        dict: Current configuration
    """
    return pilot_manager.config.model_dump()


@router.post("/config")
async def update_config(config: AutomationConfig):
    """
    Update pilot configuration

    Args:
        config: New configuration

    Returns:
        dict: Status message
    """
    rule_engine = RuleEngine(config)
    try:
        save_pilot_config(config)
    except Exception:
        logger.exception("Failed to save pilot config")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to save pilot configuration",
        ) from None
    pilot_manager.config = config
    pilot_manager.rule_engine = rule_engine
    logger.info("Pilot config updated via API")
    return {"status": "ok", "message": "Configuration updated successfully"}


@router.get("/stats")
async def get_stats():
    """
    Get pilot statistics

    Returns:
        dict: Current stats (active tasks, pending downloads, disk usage, totals, run times)
    """
    sid = await qb_login()
    tasks = await qb_get_torrents(sid) if sid else []
    auto_tasks = [t for t in tasks if has_pilot_tag(t.get('tags', ''))]

    try:
        disk_projection = await asyncio.to_thread(pilot_manager.get_download_projection, tasks)
    except DownloadDiskError:
        disk_projection = {
            "disk_usage_percent": None,
            "current_disk_usage_percent": None,
            "projected_disk_usage_percent": None,
            "active_download_remaining_bytes": 0,
            "download_budget_bytes": 0,
            "disk_usage_threshold_percent": pilot_manager.config.download.disk_usage_threshold,
        }

    return {
        "active_tasks": len(auto_tasks),
        "pending_downloads": len(pilot_manager.pending_downloads),
        "download_enabled": pilot_manager.config.download.enabled,
        "cleanup_enabled": pilot_manager.config.cleanup.enabled,
        "interval_seconds": pilot_manager.config.download.interval_seconds,
        "total_downloads": pilot_manager.total_downloads,
        "total_cleanups": pilot_manager.total_cleanups,
        **disk_projection,
        "last_run": pilot_manager.last_run,
        "next_run": pilot_manager.next_run,
        "is_running": pilot_manager.is_running_healthy(),
    }


@router.get("/dry-run")
async def dry_run():
    """
    Simulate run - returns what would be downloaded/cleaned

    Returns:
        dict: Download candidates and cleanup candidates
    """
    # Get download candidates
    torrents = state.cached_data.get('torrents', [])
    download_candidates = []

    # Login to get existing IDs
    sid = await qb_login()
    existing_mteam_ids = await qb_get_existing_mteam_ids(sid) if sid else set()
    tasks = await qb_get_torrents(sid) if sid else []
    cleanup_tasks = [t for t in tasks if is_pilot_cleanup_candidate(t, pilot_manager.config)]
    download_budget_error = None
    try:
        disk_projection = await asyncio.to_thread(pilot_manager.get_download_projection, tasks)
        download_budget_bytes = max(0, int(disk_projection["download_budget_bytes"]))
    except DownloadDiskError as e:
        download_budget_error = str(e)
        download_budget_bytes = 0
        disk_projection = {
            "disk_usage_percent": None,
            "current_disk_usage_percent": None,
            "projected_disk_usage_percent": None,
            "active_download_remaining_bytes": 0,
            "download_budget_bytes": 0,
            "disk_usage_threshold_percent": pilot_manager.config.download.disk_usage_threshold,
        }
    torrent_sizes = {str(t.get('id', '')): int(t.get('size') or 0) for t in torrents}

    try:
        persisted_cooldown_ids = pilot_manager.load_persisted_cooldown_ids()
    except Exception:
        persisted_cooldown_ids = set()

    skipped_existing = 0
    for t in torrents:
        tid = t.get('id', '')
        if tid in pilot_manager.pending_downloads:
            continue

        if pilot_manager.is_recently_cleaned_mteam_id(
            tid, persisted_cooldown_ids=persisted_cooldown_ids
        ):
            continue

        # Skip if already exists in qBittorrent
        if tid in existing_mteam_ids:
            skipped_existing += 1
            continue

        should_dl, score, reason = pilot_manager.rule_engine.evaluate_download(t)
        if should_dl:
            download_candidates.append({
                "id": tid,
                "name": t.get('name', ''),
                "size_gb": round(t.get('size', 0) / (1000**3), 2),  # Decimal (1000) to match backend format_size
                "score": score,
                "reason": reason
            })

    # Sort by score and apply the same disk-budget reservation used by real downloads.
    download_candidates.sort(key=lambda x: x['score'], reverse=True)
    budgeted_download_candidates = []
    reserved_bytes = 0
    skipped_budget = 0
    for candidate in download_candidates:
        torrent_size = torrent_sizes.get(str(candidate["id"]), 0)
        if download_budget_error is None and (
            torrent_size <= 0 or reserved_bytes + torrent_size <= download_budget_bytes
        ):
            budgeted_download_candidates.append(candidate)
            reserved_bytes += torrent_size
        else:
            skipped_budget += 1
    download_candidates = budgeted_download_candidates

    # Get cleanup candidates. Phase 1 mirrors direct per-task cleanup; Phase 2
    # previews the real sliding-window upload-speed eliminator without recording
    # a new sample.
    cleanup_candidates = []
    remaining_cleanup_tasks = []
    pending_resume = pilot_manager.schedule.pending_resume_hashes()
    preview_tasks = (
        []
        if pilot_manager._in_quiet_hours()
        else [
            task
            for task in cleanup_tasks
            if str(task.get("hash") or "").strip().lower() not in pending_resume
        ]
    )

    for task in preview_tasks:
        should_delete, reason = pilot_manager.rule_engine.evaluate_cleanup(task)
        if should_delete:
            cleanup_candidates.append({
                "name": task.get('name', ''),
                "hash": task.get('hash', ''),
                "ratio": round(task.get('ratio', 0), 2),
                "reason": reason
            })
        else:
            remaining_cleanup_tasks.append(task)
    direct_cleanup_count = len(cleanup_candidates)

    cleanup = pilot_manager.config.cleanup
    speed_cleanup_count = 0
    tasks_with_speed = []
    for task in remaining_cleanup_tasks:
        if task.get('progress', 0) < 1.0:
            continue
        if task.get('state') in PAUSED_STATES:
            continue
        if task.get('seeding_time', 0) / 3600 < cleanup.min_seed_time_hours:
            continue
        if cleanup.min_share_ratio > 0 and task.get('ratio', 0) < cleanup.min_share_ratio:
            continue

        avg_speed = pilot_manager.cleanup_tracker.get_sliding_window_speed(
            task,
            window_minutes=30,
            record=False,
        )
        if avg_speed < 0:
            continue

        cleanup_score = pilot_manager.cleanup_tracker.calculate_cleanup_score(task, avg_speed)
        if avg_speed < cleanup.min_upload_speed_kbps:
            cleanup_candidates.append({
                "name": task.get('name', ''),
                "hash": task.get('hash', ''),
                "ratio": round(task.get('ratio', 0), 2),
                "avg_speed_kbps": round(avg_speed, 1),
                "cleanup_score": cleanup_score,
                "reason": f"Low speed: {avg_speed:.1f} KB/s (30min avg)",
                "phase": "speed",
            })
            speed_cleanup_count += 1
        else:
            tasks_with_speed.append((cleanup_score, avg_speed, task))

    disk_pressure_context = None
    if direct_cleanup_count == 0 and speed_cleanup_count == 0:
        disk_pressure_context = pilot_manager.get_disk_pressure_cleanup_context(tasks)
    effective_elimination_ratio = cleanup.elimination_ratio
    elimination_phase = "elimination"
    if disk_pressure_context and cleanup.disk_pressure_elimination_ratio > effective_elimination_ratio:
        effective_elimination_ratio = cleanup.disk_pressure_elimination_ratio
        elimination_phase = "disk_pressure"

    if effective_elimination_ratio > 0 and len(tasks_with_speed) > 1:
        tasks_with_speed.sort(key=lambda item: item[0])
        to_eliminate = min(
            len(tasks_with_speed) - 1,
            max(1, int(len(tasks_with_speed) * effective_elimination_ratio / 100)),
        )
        for cleanup_score, avg_speed, task in tasks_with_speed[:to_eliminate]:
            if elimination_phase == "disk_pressure" and disk_pressure_context:
                reason = (
                    f"Disk pressure bottom {effective_elimination_ratio}%: "
                    f"budget={disk_pressure_context['download_budget_bytes']} "
                    f"< min_candidate={disk_pressure_context['min_candidate_bytes']}, "
                    f"score={cleanup_score:.4f} ({avg_speed:.1f} KB/s)"
                )
            else:
                reason = (
                    f"Bottom {effective_elimination_ratio}%: "
                    f"score={cleanup_score:.4f} ({avg_speed:.1f} KB/s)"
                )
            cleanup_candidates.append({
                "name": task.get('name', ''),
                "hash": task.get('hash', ''),
                "ratio": round(task.get('ratio', 0), 2),
                "avg_speed_kbps": round(avg_speed, 1),
                "cleanup_score": cleanup_score,
                "reason": reason,
                "phase": elimination_phase,
            })

    return {
        "download_candidates": download_candidates[:20],  # Top 20
        "total_download_candidates": len(download_candidates),
        **disk_projection,
        "download_budget_bytes": download_budget_bytes,
        "skipped_budget": skipped_budget,
        "download_budget_error": download_budget_error,
        "cleanup_candidates": cleanup_candidates,
        "total_cleanup_candidates": len(cleanup_candidates),
        "skipped_existing": skipped_existing,  # 新增：显示跳过的已存在种子数
    }


@router.post("/run-download")
async def trigger_download():
    """
    Manually trigger download cycle

    Returns:
        dict: Status message
    """
    logger.info("Manual download cycle triggered via API")
    try:
        await pilot_manager.run_download_cycle(force=True)
        return {"status": "completed", "message": "Download cycle completed"}
    except Exception as e:
        logger.error(f"Manual download cycle failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Download cycle failed: {str(e)}"
        )


@router.post("/run-cleanup")
async def trigger_cleanup():
    """
    Manually trigger cleanup cycle

    Returns:
        dict: Status message
    """
    logger.info("Manual cleanup cycle triggered via API")
    try:
        await pilot_manager.run_cleanup_cycle(force=True)
        return {"status": "completed", "message": "Cleanup cycle completed"}
    except Exception as e:
        logger.error(f"Manual cleanup cycle failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Cleanup cycle failed: {str(e)}"
        )


@router.get("/schedule/boost", response_model=PilotBoostStatus)
async def get_upload_boost():
    """Return current temporary upload boost status."""
    return pilot_manager.schedule.get_boost_status(pilot_manager.config.schedule)


@router.post("/schedule/boost", response_model=PilotBoostStatus)
async def activate_upload_boost(request: PilotBoostRequest):
    """Manually activate a temporary upload boost that auto-expires back to defaults."""
    try:
        boost_status = pilot_manager.schedule.activate_boost(
            pilot_manager.config.schedule,
            min_upload_mib=request.min_upload_mib,
            max_upload_mib=request.max_upload_mib,
            duration_minutes=request.duration_minutes,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None

    try:
        await pilot_manager.schedule.apply_upload_limit_now(pilot_manager.config.schedule)
    except Exception as exc:
        logger.warning("Immediate upload boost apply failed (will retry on next schedule tick): %s", exc)
    return boost_status


@router.delete("/schedule/boost", response_model=PilotBoostStatus)
async def cancel_upload_boost():
    """Cancel an active temporary upload boost and revert to default schedule limits."""
    pilot_manager.schedule.cancel_boost()
    try:
        await pilot_manager.schedule.apply_upload_limit_now(pilot_manager.config.schedule)
    except Exception as exc:
        logger.warning("Immediate upload limit revert failed (will retry on next schedule tick): %s", exc)
    return pilot_manager.schedule.get_boost_status(pilot_manager.config.schedule)
