"""
Pilot manager - download/cleanup cycles and background loop (领航)
"""
import asyncio
import os
import posixpath
import time
from datetime import datetime
from typing import Set, Optional
from app.models import AutomationConfig
from app.core.pilot_cache import ensure_download_cache_fresh
from app.core.pilot_config_store import (
    ensure_pilot_data_directory,
    load_pilot_config,
)
from app.core.pilot_cleanup import PilotCleanupTracker
from app.core.pilot_schedule import PAUSED_STATES, PILOT_TAG, PilotSchedule, in_quiet_hours
from app.core.pilot_disk import (
    DownloadDiskError,
    check_disk_space,
    get_disk_usage_percent,
    get_download_disk_usage,
)
from app.core.rules import RuleEngine, get_free_hours_remaining
from app.services.pilot_history import (
    get_active_cleanup_cooldowns,
    record_cleanup_cooldown,
    record_delete_outcome,
    record_grab,
)
from app.services.qbittorrent import (
    QBQueryError,
    qb_login, qb_add_torrent_file, qb_get_torrents,
    qb_delete_torrent, download_torrent_file, qb_get_existing_mteam_ids,
    _extract_mteam_id_from_tags, _resolve_mteam_id_for_torrent,
)
from app.config import BEIJING_TZ, logger, DEBUG, PILOT_DISK_QUOTA_GB
from app.constants import QB_TAG_RADAR, QB_TAG_SONAR
import app.state as state


CLEANUP_MANAGED_TAGS = {PILOT_TAG, QB_TAG_SONAR}


def has_qb_tag(tags: object, expected: str) -> bool:
    """Return True when the comma-delimited qB tag list contains expected exactly."""
    if not isinstance(tags, str):
        return False
    return any(tag.strip() == expected for tag in tags.split(","))


def has_pilot_tag(tags: object) -> bool:
    """Return True only when the comma-delimited qB tag list contains PILOT exactly."""
    return has_qb_tag(tags, PILOT_TAG)


def has_cleanup_managed_tag(tags: object) -> bool:
    """Return True for tags eligible for PILOT low-efficiency cleanup."""
    if not isinstance(tags, str):
        return False
    return any(has_qb_tag(tags, expected) for expected in CLEANUP_MANAGED_TAGS)


def _normalize_qb_path(path: object) -> Optional[str]:
    if not isinstance(path, str):
        return None
    path = path.strip()
    if not path:
        return None
    normalized = posixpath.normpath(path)
    if not normalized.startswith("/"):
        return None
    return normalized


def _path_is_under(path: object, parent: str) -> bool:
    normalized_path = _normalize_qb_path(path)
    normalized_parent = _normalize_qb_path(parent)
    if normalized_path is None or normalized_parent is None:
        return False
    return normalized_path == normalized_parent or normalized_path.startswith(f"{normalized_parent}/")


def _task_paths(task: dict) -> tuple[str, ...]:
    paths = []
    for key in ("save_path", "savePath", "content_path", "contentPath"):
        normalized = _normalize_qb_path(task.get(key))
        if normalized is not None:
            paths.append(normalized)
    return tuple(paths)


def _task_is_on_downloads_filesystem(task: dict, budget_path: str) -> bool:
    """Return True for qB tasks whose save/content path reserves bytes on /downloads."""
    budget_device = os.stat(budget_path).st_dev
    for path in _task_paths(task):
        if not _path_is_under(path, "/downloads"):
            continue

        probe_path = path
        while probe_path != "/" and not os.path.exists(probe_path):
            probe_path = posixpath.dirname(probe_path)

        try:
            if os.stat(probe_path).st_dev == budget_device:
                return True
        except OSError:
            return True
    return False


def is_pilot_cleanup_candidate(task: dict, config: AutomationConfig) -> bool:
    """Return True for destructive low-efficiency cleanup of managed farm tasks.

    Eligible tasks are isolated to the configured PILOT save path and tagged as
    either PILOT auto-downloads or SONAR manual free-farm downloads. RADAR
    downloads remain user-requested content and are always excluded.
    """
    tags = task.get("tags", "")
    if not has_cleanup_managed_tag(tags):
        return False
    if has_qb_tag(tags, QB_TAG_RADAR):
        return False
    return any(_path_is_under(path, config.download.save_path) for path in _task_paths(task))


def _torrent_size_bytes(torrent: dict) -> int:
    return int(torrent.get("size") or torrent.get("total_size") or 0)


def _torrent_downloaded_bytes(torrent: dict) -> int:
    downloaded = torrent.get("downloaded")
    if downloaded is not None:
        return int(downloaded or 0)

    size = _torrent_size_bytes(torrent)
    progress = float(torrent.get("progress") or 0)
    return int(size * progress)


def _torrent_remaining_bytes(torrent: dict) -> int:
    amount_left = torrent.get("amount_left")
    if amount_left is not None:
        return max(0, int(amount_left))
    size = _torrent_size_bytes(torrent)
    downloaded = _torrent_downloaded_bytes(torrent)
    return max(0, size - downloaded)


def _is_incomplete_active_download(torrent: dict) -> bool:
    if float(torrent.get("progress") or 0) >= 1:
        return False

    state = str(torrent.get("state") or "").lower()
    if any(marker in state for marker in ("paused", "pause", "stopped", "error")):
        return False
    return True

class PilotManager:
    """Main pilot controller"""

    def __init__(self):
        self.config: AutomationConfig = load_pilot_config()
        self.rule_engine = RuleEngine(self.config)
        self.pending_downloads: Set[str] = set()  # Prevent duplicate downloads
        self.recently_cleaned_mteam_ids: dict[str, float] = {}
        self.cleanup_tracker = PilotCleanupTracker()
        self.schedule = PilotSchedule()
        self._download_cycle_lock: Optional[asyncio.Lock] = None
        self._cleanup_cycle_lock: Optional[asyncio.Lock] = None


        # Statistics tracking
        self.total_downloads = 0
        self.total_cleanups = 0
        self.last_run: Optional[float] = None
        self.next_run: Optional[float] = None
        self.loop_started_at: Optional[float] = None
        self.last_loop_heartbeat: Optional[float] = None
        self.last_cycle_error: Optional[str] = None

        if not DEBUG:
            ensure_pilot_data_directory()

    def _get_download_cycle_lock(self) -> asyncio.Lock:
        """Lazily create download-cycle lock to avoid loop binding at import time."""
        if self._download_cycle_lock is None:
            self._download_cycle_lock = asyncio.Lock()
        return self._download_cycle_lock

    def _get_cleanup_cycle_lock(self) -> asyncio.Lock:
        """Lazily create cleanup-cycle lock to avoid loop binding at import time."""
        if self._cleanup_cycle_lock is None:
            self._cleanup_cycle_lock = asyncio.Lock()
        return self._cleanup_cycle_lock

    def get_download_projection(self, tasks: list[dict]) -> dict:
        """Return current/projected /downloads usage and bytes safe to allocate."""
        save_path, usage = get_download_disk_usage(self.config)
        threshold_percent = self.config.download.disk_usage_threshold
        active_remaining = sum(
            _torrent_remaining_bytes(task)
            for task in tasks
            if _is_incomplete_active_download(task)
            and _task_is_on_downloads_filesystem(task, save_path)
        )
        current_percent = (usage.used / usage.total) * 100
        projected_percent = ((usage.used + active_remaining) / usage.total) * 100
        threshold_headroom = usage.total * threshold_percent // 100 - usage.used
        if PILOT_DISK_QUOTA_GB:
            threshold_headroom = min(threshold_headroom, usage.free)
        download_budget_bytes = threshold_headroom - active_remaining
        return {
            "disk_usage_percent": current_percent,
            "current_disk_usage_percent": current_percent,
            "projected_disk_usage_percent": projected_percent,
            "active_download_remaining_bytes": active_remaining,
            "download_budget_bytes": download_budget_bytes,
            "disk_usage_threshold_percent": threshold_percent,
        }

    def _get_download_capacity_budget_bytes(self, tasks: list[dict]) -> int:
        """Return bytes still safe to allocate before hitting disk threshold."""
        return int(self.get_download_projection(tasks)["download_budget_bytes"])

    def _min_candidate_size_bytes(self) -> int:
        """Return the smallest configured candidate size in bytes."""
        return int(max(self.config.download.rules.min_size_gb, 0) * 1024**3)

    def get_disk_pressure_cleanup_context(self, tasks: list[dict]) -> Optional[dict]:
        """
        Return cleanup pressure context when no configured minimum-size candidate fits.

        This is intentionally tied to the download rules instead of raw free bytes:
        a few GiB free is still zero useful budget when PILOT refuses candidates
        smaller than min_size_gb.
        """
        cleanup = self.config.cleanup
        if cleanup.disk_pressure_elimination_ratio <= 0:
            return None

        min_candidate_bytes = self._min_candidate_size_bytes()
        if min_candidate_bytes <= 0:
            return None

        try:
            projection = self.get_download_projection(tasks)
        except DownloadDiskError:
            return None

        download_budget_bytes = int(projection["download_budget_bytes"])
        if download_budget_bytes >= min_candidate_bytes:
            return None

        return {
            "download_budget_bytes": download_budget_bytes,
            "min_candidate_bytes": min_candidate_bytes,
            "projected_disk_usage_percent": projection["projected_disk_usage_percent"],
        }


    def mark_loop_heartbeat(self, error: Optional[str] = None):
        """Update loop heartbeat and last error state."""
        self.last_loop_heartbeat = time.time()
        self.last_cycle_error = error

    def is_running_healthy(self) -> bool:
        """
        Check whether pilot loop appears healthy.

        Healthy means:
        - At least one policy is enabled.
        - Loop has started and produced heartbeat recently.
        """
        enabled = self.config.download.enabled or self.config.cleanup.enabled
        if not enabled:
            return False

        if self.loop_started_at is None or self.last_loop_heartbeat is None:
            return False

        # Allow 2 intervals + small buffer before considering loop stale.
        grace_seconds = max(120, self.config.download.interval_seconds * 2 + 30)
        return (time.time() - self.last_loop_heartbeat) <= grace_seconds

    def _prune_recently_cleaned_mteam_ids(self) -> None:
        cooldown_seconds = self.config.cleanup.recently_cleaned_cooldown_hours * 3600
        if cooldown_seconds <= 0:
            self.recently_cleaned_mteam_ids.clear()
            return

        now = time.time()
        expired = [
            mteam_id
            for mteam_id, cleaned_at in self.recently_cleaned_mteam_ids.items()
            if now - cleaned_at >= cooldown_seconds
        ]
        for mteam_id in expired:
            self.recently_cleaned_mteam_ids.pop(mteam_id, None)

    def load_persisted_cooldown_ids(self) -> set[str]:
        if self.config.cleanup.recently_cleaned_cooldown_hours <= 0:
            return set()
        return set(get_active_cleanup_cooldowns().keys())

    def is_recently_cleaned_mteam_id(
        self,
        mteam_id: object,
        *,
        persisted_cooldown_ids: Optional[set[str]] = None,
    ) -> bool:
        if not mteam_id:
            return False
        if self.config.cleanup.recently_cleaned_cooldown_hours <= 0:
            return False
        self._prune_recently_cleaned_mteam_ids()
        mteam_id_str = str(mteam_id)
        if mteam_id_str in self.recently_cleaned_mteam_ids:
            return True
        if persisted_cooldown_ids is not None:
            return mteam_id_str in persisted_cooldown_ids
        try:
            return mteam_id_str in self.load_persisted_cooldown_ids()
        except Exception as exc:
            logger.debug(f"读取持久化删除冷却失败: {exc}")
            return False


    def get_disk_usage_percent(self) -> Optional[float]:
        """Get current disk usage percentage."""
        return get_disk_usage_percent(self.config)

    def _in_quiet_hours(self) -> bool:
        return in_quiet_hours(self.config.schedule, datetime.now(BEIJING_TZ))

    async def run_download_cycle(self, force: bool = False):
        """
        Execute one download cycle

        Args:
            force: If True, run even if download is disabled (for manual triggers)
        """
        async with self._get_download_cycle_lock():
            if self._in_quiet_hours():
                logger.debug("Download cycle skipped: quiet hours")
                return
            if not force and not self.config.download.enabled:
                logger.debug("Download cycle skipped: disabled")
                return

            # Quota mode measures the share once, as part of the projection.
            if not PILOT_DISK_QUOTA_GB and not check_disk_space(self.config):
                logger.info("Download cycle skipped: disk usage above threshold")
                return

            # Guard against stale/error cache to avoid downloading paid torrents.
            if not await ensure_download_cache_fresh(self.config, force_refresh=force):
                logger.warning("Download cycle skipped: free list cache is stale/unavailable")
                return

            # Get current free torrents from cache
            torrents = state.cached_data.get('torrents', [])
            if not torrents:
                logger.debug("No torrents in cache, skipping download cycle")
                return

            # Login to qBittorrent first to get existing IDs
            sid = await qb_login()
            if not sid:
                logger.error("Failed to login to qBittorrent")
                return

            try:
                current_tasks = await qb_get_torrents(sid, strict=True)
                existing_mteam_ids = await qb_get_existing_mteam_ids(
                    sid, torrents=current_tasks, strict=True,
                )
            except QBQueryError as e:
                logger.warning("Download cycle skipped: %s", e)
                return

            # Check available slots before scoring and budgeting.
            auto_tasks = [t for t in current_tasks if has_pilot_tag(t.get('tags', ''))]

            try:
                download_budget_bytes = self._get_download_capacity_budget_bytes(current_tasks)
            except DownloadDiskError as e:
                logger.info("Download cycle skipped: %s", e)
                return
            if download_budget_bytes <= 0:
                logger.info(
                    "Download cycle skipped: projected download usage is above %s%% threshold",
                    self.config.download.disk_usage_threshold,
                )
                return

            max_tasks = self.config.download.max_active_tasks
            available_slots = max_tasks - len(auto_tasks)

            if available_slots <= 0:
                logger.info(f"Download cycle skipped: {len(auto_tasks)}/{max_tasks} slots used")
                return

            # Load persisted cooldowns once per cycle (fail-closed if cooldown is enabled and DB read fails)
            try:
                persisted_cooldown_ids = self.load_persisted_cooldown_ids()
            except Exception as exc:
                logger.error(f"Download cycle skipped: failed to read persisted cleanup cooldowns: {exc}")
                return

            # Filter and score candidates
            candidates = []
            skipped_existing = 0
            for t in torrents:
                tid = t.get('id', '')

                # Skip expired/free-ended items in cache
                remaining = t.get("remaining", {})
                if isinstance(remaining, dict) and remaining.get("hours", 0) <= 0:
                    continue

                # Skip if already pending
                if tid in self.pending_downloads:
                    continue

                if self.is_recently_cleaned_mteam_id(
                    tid, persisted_cooldown_ids=persisted_cooldown_ids
                ):
                    logger.debug("Skipping %s: recently cleaned", tid)
                    continue

                # Skip if already exists in qBittorrent
                if tid in existing_mteam_ids:
                    skipped_existing += 1
                    continue

                should_dl, score, reason = self.rule_engine.evaluate_download(t)
                if should_dl:
                    candidates.append((score, t, reason))

            if skipped_existing > 0:
                logger.debug(f"Skipped {skipped_existing} torrents already in qBittorrent")

            if not candidates:
                logger.debug("No download candidates after filtering")
                return

            # Sort by score (highest first)
            candidates.sort(key=lambda x: x[0], reverse=True)

            logger.info(
                f"Download cycle: {len(candidates)} candidates, "
                f"{available_slots}/{max_tasks} slots available"
            )

            # Download top candidates without overcommitting disk capacity.
            downloaded_count = 0
            reserved_bytes = 0
            for score, torrent, reason in candidates:
                if downloaded_count >= available_slots or self._in_quiet_hours():
                    break

                torrent_size = _torrent_size_bytes(torrent)
                if torrent_size <= 0:
                    logger.debug("Skipping %s: unknown torrent size", torrent.get("id"))
                    continue
                if reserved_bytes + torrent_size > download_budget_bytes:
                    logger.info(
                        "Skipping %s: projected download budget exceeded "
                        "(size=%s, budget_left=%s)",
                        torrent.get("id"),
                        torrent_size,
                        max(0, download_budget_bytes - reserved_bytes),
                    )
                    continue

                tid = torrent['id']
                self.pending_downloads.add(tid)
                try:
                    success = await self._download_torrent(
                        {**torrent, "_pilot_decision_reason": reason},
                        sid,
                        score,
                    )
                    if success:
                        downloaded_count += 1
                        reserved_bytes += torrent_size
                finally:
                    self.pending_downloads.discard(tid)

            if downloaded_count > 0:
                self.total_downloads += downloaded_count
                self.last_run = time.time()
                logger.info(f"Downloaded {downloaded_count} torrents in this cycle (total: {self.total_downloads})")
    async def _download_torrent(self, torrent: dict, sid: str, score: float) -> bool:
        """
        Download single torrent

        Args:
            torrent: Torrent metadata dict
            sid: qBittorrent session ID
            score: Pre-calculated score for this torrent

        Returns:
            bool: True if successful
        """
        tid = torrent['id']
        name = torrent.get('name', tid)

        # Download .torrent file
        content = await download_torrent_file(tid)
        if not content:
            logger.error(f"Failed to download .torrent file for {name}")
            return False

        if self._in_quiet_hours():
            return False

        # Add to qBittorrent with path isolation
        success = await qb_add_torrent_file(
            content,
            sid,
            tag="PILOT",
            savepath=self.config.download.save_path,
            mteam_id=tid,
        )

        if success:
            logger.info(f"✅ Downloaded: {name} (score: {score:.4f})")
            record_grab(
                str(tid),
                name=name,
                size_bytes=_torrent_size_bytes(torrent),
                discount=torrent.get("discount"),
                discount_end_time=torrent.get("discount_end_time"),
                free_hours_remaining=get_free_hours_remaining(torrent),
                seeders=torrent.get("seeders"),
                leechers=torrent.get("leechers"),
                score=score,
                decision_reason=torrent.get("_pilot_decision_reason"),
            )
            return True
        else:
            logger.error(f"Failed to add torrent to qBittorrent: {name}")
            return False

    async def run_cleanup_cycle(self, force: bool = False):
        """
        Execute cleanup cycle with bottom performers elimination

        Args:
            force: If True, run even if cleanup is disabled (for manual triggers)
        """
        async with self._get_cleanup_cycle_lock():
            if not force and not self.config.cleanup.enabled:
                logger.debug("Cleanup cycle skipped: disabled")
                return
            if not force and self._in_quiet_hours():
                self.cleanup_tracker.upload_history.clear()
                logger.debug("Cleanup cycle skipped: quiet hours")
                return

            sid = await qb_login()
            if not sid:
                logger.error("Failed to login to qBittorrent for cleanup")
                return

            try:
                tasks = await qb_get_torrents(sid, strict=True)
            except QBQueryError as e:
                logger.warning("Cleanup cycle skipped: %s", e)
                return
            pending_resume = frozenset() if force else self.schedule.pending_resume_hashes()
            auto_tasks = [
                t
                for t in tasks
                if is_pilot_cleanup_candidate(t, self.config)
                and str(t.get("hash") or "").strip().lower() not in pending_resume
            ]
            if pending_resume:
                for pending_hash in pending_resume:
                    self.cleanup_tracker.upload_history.pop(pending_hash, None)

            if not auto_tasks:
                logger.debug("No managed farm tasks to clean up")
                return

            logger.info(f"Cleanup: checking {len(auto_tasks)} managed farm tasks")
            cleanup = self.config.cleanup
            deleted_count = 0
            phase1_deleted_count = 0

            # Phase 1: Individual cleanup
            remaining_tasks = []
            for task in auto_tasks:
                should_delete, reason = self.rule_engine.evaluate_cleanup(task)
                if should_delete:
                    if await self._delete_task(task, sid, reason, force=force):
                        deleted_count += 1
                        phase1_deleted_count += 1
                else:
                    remaining_tasks.append(task)
                    logger.debug(f"Keep: {task.get('name', '')[:50]} - {reason}")

            disk_pressure_context = None
            if phase1_deleted_count == 0:
                disk_pressure_context = self.get_disk_pressure_cleanup_context(tasks)
                if disk_pressure_context:
                    logger.info(
                        "Cleanup disk pressure: budget=%s bytes < min candidate=%s bytes "
                        "(projected %.1f%%)",
                        disk_pressure_context["download_budget_bytes"],
                        disk_pressure_context["min_candidate_bytes"],
                        disk_pressure_context["projected_disk_usage_percent"],
                    )

            # Phase 2: Bottom performers elimination (only for mature seeds)
            if remaining_tasks:
                # Filter mature seeds: completed + seeding_time > min_seed_time_hours
                mature_tasks = []
                for task in remaining_tasks:
                    progress = task.get('progress', 0)
                    seeding_time_hours = task.get('seeding_time', 0) / 3600

                    # Skip downloading tasks
                    if progress < 1.0:
                        logger.debug(f"Phase2 skip (downloading): {task.get('name', '')[:50]}")
                        continue

                    # Skip paused/stopped tasks so inactive windows never trigger low-speed deletion
                    if task.get("state") in PAUSED_STATES:
                        logger.debug(
                            f"Phase2 skip (paused state {task.get('state')}): {task.get('name', '')[:50]}"
                        )
                        continue

                    # Skip tasks with insufficient seeding time
                    if seeding_time_hours < cleanup.min_seed_time_hours:
                        logger.debug(f"Phase2 skip (seeding {seeding_time_hours:.2f}h): {task.get('name', '')[:50]}")
                        continue

                    if cleanup.min_share_ratio > 0 and task.get('ratio', 0) < cleanup.min_share_ratio:
                        logger.debug(f"Phase2 skip (ratio protected): {task.get('name', '')[:50]}")
                        continue

                    mature_tasks.append(task)

                # Get active hashes for history cleanup
                active_hashes = {t.get('hash', '') for t in mature_tasks}
                self.cleanup_tracker.cleanup_upload_history(active_hashes)

                # Calculate sliding window speed for each task
                tasks_with_speed = []
                for task in mature_tasks:
                    avg_speed = self.cleanup_tracker.get_sliding_window_speed(
                        task,
                        window_minutes=30,
                    )
                    if avg_speed >= 0:  # Has enough data
                        task['_avg_speed_kbps'] = avg_speed
                        tasks_with_speed.append(task)
                    else:
                        # Not enough history, skip this task for now
                        logger.debug(f"Skip speed check (not enough history): {task.get('name', '')[:50]}")

                # Calculate cleanup score for each task
                for task in tasks_with_speed:
                    task['_cleanup_score'] = self.cleanup_tracker.calculate_cleanup_score(
                        task,
                        task['_avg_speed_kbps'],
                    )
                speed_deleted_count = 0

                # Sort by cleanup score (lowest first - lowest score = delete first)
                tasks_with_speed.sort(key=lambda t: t['_cleanup_score'])

                # Condition A: Delete tasks below speed threshold
                for task in tasks_with_speed:
                    avg_speed = task['_avg_speed_kbps']
                    if avg_speed < cleanup.min_upload_speed_kbps:
                        if await self._delete_task(
                            task,
                            sid,
                            f"Low speed: {avg_speed:.1f} KB/s (30min avg)",
                            force=force,
                        ):
                            deleted_count += 1
                            speed_deleted_count += 1

                if speed_deleted_count > 0:
                    disk_pressure_context = None
                # Condition B: Eliminate lowest scored mature seeds. Normally this
                # follows the explicit elimination_ratio; under disk pressure, a
                # separate pressure ratio can free one cold seed so the next cycle
                # can admit a minimum-size candidate without raising disk limits.
                effective_elimination_ratio = cleanup.elimination_ratio
                elimination_reason_prefix = f"Bottom {effective_elimination_ratio}%"
                if disk_pressure_context:
                    pressure_ratio = cleanup.disk_pressure_elimination_ratio
                    if pressure_ratio > effective_elimination_ratio:
                        effective_elimination_ratio = pressure_ratio
                        elimination_reason_prefix = (
                            f"Disk pressure bottom {pressure_ratio}% "
                            f"(budget={disk_pressure_context['download_budget_bytes']} "
                            f"< min_candidate={disk_pressure_context['min_candidate_bytes']})"
                        )

                if effective_elimination_ratio > 0 and tasks_with_speed:
                    still_remaining = [
                        t for t in tasks_with_speed
                        if t['_avg_speed_kbps'] >= cleanup.min_upload_speed_kbps
                    ]
                    eligible_count = len(still_remaining)
                    if eligible_count > 1:  # Keep at least one eligible task
                        to_eliminate = min(
                            eligible_count - 1,
                            max(1, int(eligible_count * effective_elimination_ratio / 100)),
                        )
                        # Delete from lowest score
                        for task in still_remaining[:to_eliminate]:
                            avg_speed = task['_avg_speed_kbps']
                            cleanup_score = task['_cleanup_score']
                            reason = (
                                f"{elimination_reason_prefix}: "
                                f"score={cleanup_score:.4f} ({avg_speed:.1f} KB/s)"
                            )
                            if await self._delete_task(task, sid, reason, force=force):
                                deleted_count += 1

            if deleted_count > 0:
                self.total_cleanups += deleted_count
                self.last_run = time.time()
                logger.info(f"Cleaned {deleted_count} tasks in this cycle (total: {self.total_cleanups})")

    async def _delete_task(
        self,
        task: dict,
        sid: str,
        reason: str,
        *,
        force: bool = False,
    ) -> bool:
        """
        Helper to delete a task with logging

        Args:
            task: qBittorrent task dict
            sid: qBittorrent session ID
            reason: Reason for deletion (for logging)
            force: If True, bypass automatic quiet-hours / pending-resume rechecks

        Returns:
            bool: True if successful
        """
        hash_ = task.get('hash', '')
        name = task.get('name', hash_)[:50]
        if not is_pilot_cleanup_candidate(task, self.config):
            logger.warning("Cleanup vetoed for %s: task is not isolated managed farm content", name)
            return False
        mteam_id = _extract_mteam_id_from_tags(task.get("tags", ""))
        if not mteam_id and hash_:
            try:
                mteam_id = await _resolve_mteam_id_for_torrent(task, sid) or ""
            except Exception as exc:
                logger.debug(f"删除前解析 M-Team ID 失败 ({hash_}): {exc}")
        if not force and (
            self._in_quiet_hours()
            or (hash_ and hash_.strip().lower() in self.schedule.pending_resume_hashes())
        ):
            logger.info("Cleanup delete skipped for %s: quiet hours or pending schedule resume", name)
            return False
        success = await qb_delete_torrent(hash_, sid, delete_files=True)
        if success and self.config.cleanup.recently_cleaned_cooldown_hours > 0 and mteam_id:
            now = time.time()
            self.recently_cleaned_mteam_ids[mteam_id] = now
            record_cleanup_cooldown(
                mteam_id,
                now + self.config.cleanup.recently_cleaned_cooldown_hours * 3600,
            )
        if success:
            logger.info(f"🗑️  Deleted: {name} - {reason}")
            record_delete_outcome(
                mteam_id=mteam_id,
                hash=hash_ or None,
                uploaded_bytes=task.get("uploaded"),
                ratio=task.get("ratio"),
                delete_reason=reason,
            )
        return success

def calculate_torrent_score(torrent: dict) -> float:
    """
    Helper to calculate score for a torrent using global manager's rules

    Args:
        torrent: Torrent metadata dict

    Returns:
        float: Calculated score
    """
    from app.core.rules import calculate_score
    return calculate_score(torrent, pilot_manager.config.download.rules)


# Global singleton
pilot_manager = PilotManager()


async def run_pilot_cycle_once():
    if pilot_manager.config.cleanup_before_download:
        await pilot_manager.run_cleanup_cycle()
        await pilot_manager.run_download_cycle()
    else:
        await pilot_manager.run_download_cycle()
        await pilot_manager.run_cleanup_cycle()


async def pilot_loop():
    """Independent background loop task"""
    logger.info("Pilot loop started")
    pilot_manager.loop_started_at = time.time()
    pilot_manager.mark_loop_heartbeat()

    while True:
        cycle_error: Optional[str] = None
        try:
            await run_pilot_cycle_once()
        except Exception as e:
            cycle_error = str(e)
            logger.error(f"Pilot cycle error: {e}", exc_info=True)
        finally:
            pilot_manager.mark_loop_heartbeat(error=cycle_error)

        interval = pilot_manager.config.download.interval_seconds
        pilot_manager.next_run = time.time() + interval
        await asyncio.sleep(interval)


async def pilot_schedule_loop():
    await pilot_manager.schedule.run(lambda: pilot_manager.config.schedule)
