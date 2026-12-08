"""
Pure qBittorrent formatting and tracker helpers.
"""

import base64
import math
import re
import time
from typing import Dict, List, Optional

import httpx

from app.config import logger
from app.constants import QB_TAG_RADAR, QB_TAG_SONAR


# FREE expiry cleanup applies to automatic seeding tags.
AUTO_DELETE_TAGS = {QB_TAG_SONAR, "PILOT"}


def split_qb_tags(tags: str) -> set[str]:
    if not isinstance(tags, str):
        return set()
    return {tag.strip() for tag in tags.split(",") if tag.strip()}


def has_auto_delete_tags(task: Dict) -> bool:
    tags = split_qb_tags(task.get("tags", ""))
    return bool(tags.intersection(AUTO_DELETE_TAGS)) and QB_TAG_RADAR not in tags


def qb_progress(task: Dict) -> Optional[float]:
    value = task.get("progress")
    if isinstance(value, bool):
        return None
    try:
        progress = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return progress if math.isfinite(progress) and progress >= 0 else None


def is_qb_add_success(response: httpx.Response) -> bool:
    """
    Validate qBittorrent add-torrent response.

    qBittorrent may return HTTP 200 with non-success body (e.g. duplicate/rejected).
    """
    if not 200 <= response.status_code < 300:
        return False
    if response.status_code == 200 and (response.text or "").strip().lower() in ("ok.", "ok"):
        return True

    try:
        result = response.json()
    except ValueError:
        return False
    if not isinstance(result, dict):
        return False

    success_count = result.get("success_count")
    added_ids = result.get("added_torrent_ids")
    return (
        (type(success_count) is int and success_count > 0)
        or (isinstance(added_ids, list) and bool(added_ids))
    )


def calculate_torrent_health(torrent: Dict, trackers: List[Dict]) -> Dict:
    """
    Calculate torrent health for PANEL display.
    """
    has_working_tracker = any(
        t.get("status") == 2
        for t in trackers
        if t.get("url", "").startswith("http")
    )

    state = torrent.get("state", "")
    if state in ("error", "missingFiles"):
        return {"score": 0, "status": "error", "reason": "文件损坏"}

    if not has_working_tracker:
        return {"score": 25, "status": "degraded", "reason": "Tracker离线"}

    if torrent.get("progress", 0) >= 1.0:
        last_activity = torrent.get("last_activity", 0)
        if last_activity > 0:
            idle_seconds = time.time() - last_activity
            if idle_seconds > 259200:
                idle_days = int(idle_seconds / 86400)
                return {
                    "score": 50,
                    "status": "warning",
                    "reason": f"{idle_days}天无上传",
                }

    return {"score": 100, "status": "healthy", "reason": ""}


def extract_mteam_id_from_trackers(trackers: List[Dict]) -> Optional[str]:
    """
    Extract M-Team torrent ID from tracker URLs.
    """
    for tracker in trackers:
        tracker_url = tracker.get("url", "")
        if "m-team" not in tracker_url.lower():
            continue

        match = re.search(r"torrent_id=(\d+)", tracker_url)
        if match:
            return match.group(1)

        try:
            if "credential=" in tracker_url:
                credential_match = re.search(
                    r"credential=([A-Za-z0-9+/=]+)",
                    tracker_url,
                )
                if credential_match:
                    credential_b64 = credential_match.group(1)
                    decoded = base64.b64decode(credential_b64).decode(
                        "utf-8",
                        errors="ignore",
                    )
                    tid_match = re.search(r"tid=(\d+)", decoded)
                    if tid_match:
                        return tid_match.group(1)
        except Exception as e:
            logger.debug(f"解析 credential 失败: {e}")
            continue

    return None
