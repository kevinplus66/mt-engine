"""Beijing-time quiet hours and qBittorrent upload limit scheduling."""

import asyncio
import json
import os
import random
import time
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Callable

from app.config import BEIJING_TZ, logger
from app.constants import QB_TAG_RADAR
from app.core.pilot_config_store import DATA_DIR
from app.models import PilotScheduleConfig
from app.services.qbittorrent import (
    INFO_HASH_RE,
    QBQueryError,
    qb_get_torrents,
    qb_login,
    qb_pause_torrents,
    qb_resume_torrents,
    qb_set_upload_limit,
)
from app.services.qbittorrent_helpers import split_qb_tags


PILOT_TAG = "PILOT"
EXCLUDED_TAGS = {"保种魔力", "考核下载", "radar", QB_TAG_RADAR.casefold()}
ACTIVE_STATES = {
    "allocating", "checkingDL", "checkingUP", "checkingResumeData",
    "downloading", "forcedDL", "forcedMetaDL", "forcedUP", "metaDL",
    "moving", "queuedDL", "queuedUP", "stalledDL", "stalledUP", "uploading",
}
PAUSED_STATES = {"pausedDL", "pausedUP", "stoppedDL", "stoppedUP"}
TICK_SECONDS = 60
SCHEDULE_STATE_FILE = DATA_DIR / "pilot_schedule_state.json"


def in_quiet_hours(config: PilotScheduleConfig, now: datetime) -> bool:
    if not config.quiet_hours_enabled:
        return False
    hour = now.astimezone(BEIJING_TZ).hour
    start, end = config.quiet_start_hour, config.quiet_end_hour
    if start > end:
        return hour >= start or hour < end
    return start <= hour < end


def _eligible(task: dict, *, states: set[str], allowed_hashes: set[str] | None = None) -> bool:
    tags = split_qb_tags(task.get("tags", ""))
    torrent_hash = str(task.get("hash") or "").strip().lower()
    if allowed_hashes is not None and torrent_hash not in allowed_hashes:
        return False
    return (
        PILOT_TAG in tags
        and EXCLUDED_TAGS.isdisjoint(tag.casefold() for tag in tags)
        and task.get("state") in states
    )


class PilotSchedule:
    def __init__(self, state_path: Path | None = None) -> None:
        self._state_path = state_path or SCHEDULE_STATE_FILE
        self._paused_hashes: set[str] = self._load_paused_hashes()
        self._next_upload_update: float | None = None

    def pending_resume_hashes(self) -> frozenset[str]:
        """Return hashes paused by the quiet-hours scheduler and not yet resumed."""
        return frozenset(self._paused_hashes)

    def _load_paused_hashes(self) -> set[str]:
        try:
            if not self._state_path.exists():
                return set()
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            raw = data.get("paused_hashes", []) if isinstance(data, dict) else []
            return {
                h.strip().lower()
                for h in raw
                if isinstance(h, str) and INFO_HASH_RE.fullmatch(h.strip())
            }
        except Exception as exc:
            logger.warning("Failed to load PILOT schedule state from %s: %s", self._state_path, exc)
            return set()

    def _save_paused_hashes(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"paused_hashes": sorted(self._paused_hashes)}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, self._state_path)
        except Exception as exc:
            logger.warning("Failed to persist PILOT schedule state to %s: %s", self._state_path, exc)

    async def tick(
        self,
        config: PilotScheduleConfig,
        get_config: Callable[[], PilotScheduleConfig] | None = None,
    ) -> float:
        """Enforce the current schedule and return the delay until the next tick."""
        quiet = in_quiet_hours(config, datetime.now(BEIJING_TZ))
        if not config.dynamic_upload_limit_enabled:
            self._next_upload_update = None

        need_resume = not quiet and bool(self._paused_hashes)
        update_upload = (
            not quiet
            and config.dynamic_upload_limit_enabled
            and (self._next_upload_update is None or time.monotonic() >= self._next_upload_update)
        )
        if quiet or need_resume or update_upload:
            sid = await qb_login()
            if not sid:
                return TICK_SECONDS
            if quiet:
                await self._pause_quiet_hours(sid)
            elif need_resume:
                await self._resume_scheduler_paused(sid)
            if update_upload:
                # Re-read live policy immediately before writing to discard stale in-flight ticks.
                live_config = get_config() if get_config is not None else config
                live_quiet = in_quiet_hours(live_config, datetime.now(BEIJING_TZ))
                if live_quiet or not live_config.dynamic_upload_limit_enabled:
                    if not live_config.dynamic_upload_limit_enabled:
                        self._next_upload_update = None
                else:
                    limit = int(
                        random.uniform(live_config.min_upload_mib, live_config.max_upload_mib) * 1024**2
                    )
                    if await qb_set_upload_limit(sid, limit):
                        delay = random.randint(
                            live_config.jitter_min_minutes * 60,
                            live_config.jitter_max_minutes * 60,
                        )
                        self._next_upload_update = time.monotonic() + delay

        if not quiet and self._next_upload_update is not None:
            remaining = self._next_upload_update - time.monotonic()
            if remaining > 0:
                return min(TICK_SECONDS, remaining)
        return TICK_SECONDS

    async def _pause_quiet_hours(self, sid: str) -> bool:
        eligible = partial(_eligible, states=ACTIVE_STATES)
        try:
            tasks = await qb_get_torrents(sid, strict=True)
        except QBQueryError as error:
            logger.warning("PILOT schedule could not list qBittorrent torrents: %s", error)
            return False
        hashes = [
            task["hash"].strip().lower()
            for task in tasks
            if isinstance(task.get("hash"), str)
            and INFO_HASH_RE.fullmatch(task["hash"].strip())
            and eligible(task)
        ]
        if not hashes:
            return True
        result = await qb_pause_torrents(sid, hashes, eligible=eligible)
        if result["success"]:
            failed = {h.strip().lower() for h in result.get("failed", []) if isinstance(h, str)}
            paused = set(hashes) - failed
            if paused:
                self._paused_hashes.update(paused)
                self._save_paused_hashes()
        return result["success"] and not result["failed"]

    async def _resume_scheduler_paused(self, sid: str) -> bool:
        if not self._paused_hashes:
            return True
        try:
            tasks = await qb_get_torrents(sid, strict=True)
        except QBQueryError as error:
            logger.warning("PILOT schedule could not list qBittorrent torrents for resume: %s", error)
            return False

        owned = set(self._paused_hashes)
        resume_eligible = partial(_eligible, states=PAUSED_STATES, allowed_hashes=owned)
        to_resume = [
            task["hash"].strip().lower()
            for task in tasks
            if isinstance(task.get("hash"), str)
            and INFO_HASH_RE.fullmatch(task["hash"].strip())
            and resume_eligible(task)
        ]

        # Drop tracked hashes that are gone, already active, or no longer eligible.
        still_applicable = set(to_resume)
        stale = self._paused_hashes - still_applicable
        if stale:
            self._paused_hashes.difference_update(stale)
            self._save_paused_hashes()

        if not to_resume:
            return True

        result = await qb_resume_torrents(sid, to_resume, eligible=resume_eligible)
        if result["success"]:
            failed = {h.strip().lower() for h in result.get("failed", []) if isinstance(h, str)}
            resumed = set(to_resume) - failed
            if resumed:
                self._paused_hashes.difference_update(resumed)
                self._save_paused_hashes()
        return result["success"] and not result["failed"]

    async def run(self, get_config: Callable[[], PilotScheduleConfig]) -> None:
        while True:
            try:
                delay = await self.tick(get_config(), get_config=get_config)
            except Exception:
                logger.exception("PILOT schedule tick failed")
                delay = TICK_SECONDS
            await asyncio.sleep(delay)
