"""Beijing-time quiet hours and qBittorrent upload limit scheduling."""

import asyncio
import json
import os
import random
import time
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Callable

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


def compute_boost_expiry(
    config: PilotScheduleConfig,
    now: datetime,
    duration_minutes: int | None = None,
) -> datetime:
    """Compute the Beijing-time expiration for a manual upload boost."""
    beijing_now = now.astimezone(BEIJING_TZ)
    duration_expiry = (
        beijing_now + timedelta(minutes=duration_minutes)
        if duration_minutes is not None
        else None
    )
    quiet_expiry: datetime | None = None
    if config.quiet_hours_enabled and config.quiet_start_hour != config.quiet_end_hour:
        candidate = beijing_now.replace(
            hour=config.quiet_start_hour,
            minute=0,
            second=0,
            microsecond=0,
        )
        if candidate <= beijing_now:
            candidate += timedelta(days=1)
        quiet_expiry = candidate

    if duration_expiry is not None and quiet_expiry is not None:
        return min(duration_expiry, quiet_expiry)
    if duration_expiry is not None:
        return duration_expiry
    if quiet_expiry is not None:
        return quiet_expiry
    return beijing_now + timedelta(hours=8)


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
        self._paused_hashes: set[str] = set()
        self._boost: dict[str, float] | None = None
        self._load_state()
        self._next_upload_update: float | None = None

    def pending_resume_hashes(self) -> frozenset[str]:
        """Return hashes paused by the quiet-hours scheduler and not yet resumed."""
        return frozenset(self._paused_hashes)

    def _load_state(self) -> None:
        try:
            if not self._state_path.exists():
                return
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            raw_hashes = data.get("paused_hashes", [])
            if isinstance(raw_hashes, list):
                self._paused_hashes = {
                    h.strip().lower()
                    for h in raw_hashes
                    if isinstance(h, str) and INFO_HASH_RE.fullmatch(h.strip())
                }
            raw_boost = data.get("boost")
            if isinstance(raw_boost, dict):
                try:
                    min_mib = float(raw_boost["min_upload_mib"])
                    max_mib = float(raw_boost["max_upload_mib"])
                    activated_at = float(raw_boost["activated_at"])
                    expires_at = float(raw_boost["expires_at"])
                    if 0.1 <= min_mib <= max_mib <= 500.0 and expires_at > activated_at:
                        self._boost = {
                            "min_upload_mib": min_mib,
                            "max_upload_mib": max_mib,
                            "activated_at": activated_at,
                            "expires_at": expires_at,
                        }
                except (KeyError, TypeError, ValueError):
                    self._boost = None
        except Exception as exc:
            logger.warning("Failed to load PILOT schedule state from %s: %s", self._state_path, exc)
            self._paused_hashes = set()
            self._boost = None

    def _save_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            payload: dict[str, Any] = {"paused_hashes": sorted(self._paused_hashes)}
            if self._boost is not None:
                payload["boost"] = self._boost
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._state_path)
        except Exception as exc:
            logger.warning("Failed to persist PILOT schedule state to %s: %s", self._state_path, exc)

    def _save_paused_hashes(self) -> None:
        self._save_state()

    def _active_boost(
        self,
        config: PilotScheduleConfig,
        now: datetime | None = None,
    ) -> dict[str, float] | None:
        if self._boost is None:
            return None
        current = (now or datetime.now(BEIJING_TZ)).astimezone(BEIJING_TZ)
        if in_quiet_hours(config, current) or current.timestamp() >= self._boost["expires_at"]:
            self._boost = None
            self._next_upload_update = None
            self._save_state()
            logger.info("PILOT upload boost expired or cleared by quiet hours; reverting to default limits")
            return None
        return self._boost

    def activate_boost(
        self,
        config: PilotScheduleConfig,
        *,
        min_upload_mib: float,
        max_upload_mib: float,
        duration_minutes: int | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(BEIJING_TZ)
        if in_quiet_hours(config, now):
            raise ValueError("Cannot activate upload boost during quiet hours")
        expires_at = compute_boost_expiry(config, now, duration_minutes=duration_minutes)
        self._boost = {
            "min_upload_mib": float(min_upload_mib),
            "max_upload_mib": float(max_upload_mib),
            "activated_at": now.timestamp(),
            "expires_at": expires_at.timestamp(),
        }
        self._next_upload_update = None
        self._save_state()
        logger.info(
            "PILOT upload boost activated: %.1f-%.1f MiB/s until %s",
            min_upload_mib,
            max_upload_mib,
            expires_at.isoformat(),
        )
        return self.get_boost_status(config, now=now)

    def cancel_boost(self) -> bool:
        if self._boost is None:
            return False
        self._boost = None
        self._next_upload_update = None
        self._save_state()
        logger.info("PILOT upload boost cancelled manually; reverting to default limits")
        return True

    def get_boost_status(
        self,
        config: PilotScheduleConfig,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        current = (now or datetime.now(BEIJING_TZ)).astimezone(BEIJING_TZ)
        boost = self._active_boost(config, current)
        if boost is None:
            return {
                "active": False,
                "min_upload_mib": None,
                "max_upload_mib": None,
                "activated_at": None,
                "expires_at": None,
                "remaining_seconds": None,
            }
        activated_dt = datetime.fromtimestamp(boost["activated_at"], tz=BEIJING_TZ)
        expires_dt = datetime.fromtimestamp(boost["expires_at"], tz=BEIJING_TZ)
        remaining = max(0, int(boost["expires_at"] - current.timestamp()))
        return {
            "active": True,
            "min_upload_mib": boost["min_upload_mib"],
            "max_upload_mib": boost["max_upload_mib"],
            "activated_at": activated_dt.isoformat(),
            "expires_at": expires_dt.isoformat(),
            "remaining_seconds": remaining,
        }

    async def apply_upload_limit_now(self, config: PilotScheduleConfig) -> bool:
        """Immediately push the current effective upload limit to qBittorrent."""
        now = datetime.now(BEIJING_TZ)
        if in_quiet_hours(config, now):
            return False
        active_boost = self._active_boost(config, now)
        if active_boost is None and not config.dynamic_upload_limit_enabled:
            return False
        sid = await qb_login()
        if not sid:
            return False
        min_mib = active_boost["min_upload_mib"] if active_boost is not None else config.min_upload_mib
        max_mib = active_boost["max_upload_mib"] if active_boost is not None else config.max_upload_mib
        limit = int(random.uniform(min_mib, max_mib) * 1024**2)
        if await qb_set_upload_limit(sid, limit):
            delay = random.randint(
                config.jitter_min_minutes * 60,
                config.jitter_max_minutes * 60,
            )
            self._next_upload_update = time.monotonic() + delay
            return True
        return False

    async def tick(
        self,
        config: PilotScheduleConfig,
        get_config: Callable[[], PilotScheduleConfig] | None = None,
    ) -> float:
        """Enforce the current schedule and return the delay until the next tick."""
        now = datetime.now(BEIJING_TZ)
        quiet = in_quiet_hours(config, now)
        active_boost = self._active_boost(config, now)
        if not config.dynamic_upload_limit_enabled and active_boost is None:
            self._next_upload_update = None

        need_resume = not quiet and bool(self._paused_hashes)
        update_upload = (
            not quiet
            and (config.dynamic_upload_limit_enabled or active_boost is not None)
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
                live_now = datetime.now(BEIJING_TZ)
                live_quiet = in_quiet_hours(live_config, live_now)
                live_boost = self._active_boost(live_config, live_now)
                if live_quiet or (not live_config.dynamic_upload_limit_enabled and live_boost is None):
                    if not live_config.dynamic_upload_limit_enabled and live_boost is None:
                        self._next_upload_update = None
                else:
                    min_mib = live_boost["min_upload_mib"] if live_boost is not None else live_config.min_upload_mib
                    max_mib = live_boost["max_upload_mib"] if live_boost is not None else live_config.max_upload_mib
                    limit = int(random.uniform(min_mib, max_mib) * 1024**2)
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
