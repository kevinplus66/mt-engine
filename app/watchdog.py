"""Pause incomplete managed downloads during an mt-engine outage."""

import argparse
import asyncio
import os

import httpx

from app.config import QBITTORRENT_PASSWORD, QBITTORRENT_URL, QBITTORRENT_USER, logger, safe_int
from app.services.qbittorrent import (
    INFO_HASH_RE,
    QBQueryError,
    qb_get_torrents,
    qb_login,
    qb_pause_torrents,
)
from app.services.qbittorrent_helpers import has_auto_delete_tags, qb_progress, split_qb_tags


# Queued and checking downloads may start transferring without user intervention.
ACTIVE_DOWNLOAD_STATES = (
    "downloading", "stalledDL", "metaDL", "queuedDL", "forcedDL",
    "checkingDL", "allocating", "forcedMetaDL",
)


EXCLUDED_WATCHDOG_TAGS = frozenset({"radar", "保种魔力", "考核下载"})


def _eligible(task: dict) -> bool:
    progress = qb_progress(task)
    normalized_tags = {tag.lower() for tag in split_qb_tags(task.get("tags", ""))}
    return (
        progress is not None
        and progress < 1
        and task.get("state") in ACTIVE_DOWNLOAD_STATES
        and has_auto_delete_tags(task)
        and EXCLUDED_WATCHDOG_TAGS.isdisjoint(normalized_tags)
    )


class Watchdog:
    def __init__(self, health_url: str, failure_threshold: int, timeout: int):
        self.health_url = health_url
        self.failure_threshold = failure_threshold
        self.timeout = timeout
        self.failures = 0

    async def tick(self, client: httpx.AsyncClient) -> None:
        """Probe once and enforce the pause while the outage persists."""
        try:
            response = await client.get(self.health_url, timeout=self.timeout)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("status") != "ok":
                raise ValueError(f"unexpected health payload: {payload!r}")
        except (httpx.HTTPError, ValueError) as error:
            if self.failures < self.failure_threshold:
                self.failures += 1
                logger.warning(
                    "Watchdog health probe failed (%d/%d): %s",
                    self.failures, self.failure_threshold, error,
                )
                if self.failures == self.failure_threshold:
                    logger.warning("Watchdog outage threshold reached")
        else:
            if self.failures >= self.failure_threshold:
                logger.info("Watchdog detected mt-engine recovery. Paused torrents remain paused.")
            self.failures = 0
            return

        if self.failures >= self.failure_threshold:
            await self._pause_downloads()

    async def _pause_downloads(self) -> None:
        sid = await qb_login()
        if not sid:
            logger.warning("Watchdog could not log in to qBittorrent. Will retry on the next failed probe.")
            return
        try:
            tasks = await qb_get_torrents(sid, strict=True)
        except QBQueryError as error:
            logger.warning("Watchdog could not list qBittorrent torrents: %s", error)
            return

        hashes = [
            task["hash"] for task in tasks
            if INFO_HASH_RE.fullmatch(task["hash"]) and _eligible(task)
        ]
        if not hashes:
            return

        # Recheck against the fresh list used by the mutation guard.
        result = await qb_pause_torrents(sid, hashes, eligible=_eligible)
        if result["paused_count"]:
            logger.warning("Watchdog paused %d incomplete managed downloads", result["paused_count"])
        if not result["success"] or result["failed"]:
            logger.warning("Watchdog could not pause every candidate. Will recheck on the next failed probe.")


async def _run(once: bool) -> None:
    if not all((QBITTORRENT_URL, QBITTORRENT_USER, QBITTORRENT_PASSWORD)):
        logger.info("Watchdog is idle until qBittorrent credentials and URL are configured.")
        if not once:
            await asyncio.Event().wait()
        return

    watchdog = Watchdog(
        os.getenv("WATCHDOG_HEALTH_URL") or "http://mt-engine:5050/health",
        safe_int(os.getenv("WATCHDOG_FAILURE_THRESHOLD", "3"), 3, min_val=1),
        safe_int(os.getenv("WATCHDOG_TIMEOUT_SECONDS", "10"), 10, min_val=1),
    )
    interval = safe_int(os.getenv("WATCHDOG_INTERVAL_SECONDS", "60"), 60, min_val=1)
    async with httpx.AsyncClient() as client:
        if once:
            await watchdog.tick(client)
            return
        while True:
            await asyncio.sleep(interval)
            await watchdog.tick(client)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one tick (set failure threshold to 1 to enforce a pause)",
    )
    asyncio.run(_run(parser.parse_args().once))


if __name__ == "__main__":
    main()
