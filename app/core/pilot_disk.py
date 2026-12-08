"""
Pilot disk capacity checks.
"""

import os
import shutil
import stat
from typing import Optional

from app.config import PILOT_DISK_QUOTA_GB, logger
from app.models import AutomationConfig


DOWNLOADS_ROOT = "/downloads"


class DownloadDiskError(RuntimeError):
    """Raised when the configured PILOT download path is unsafe to budget."""


def _validate_download_path(path: str) -> str:
    if path != DOWNLOADS_ROOT and not path.startswith(f"{DOWNLOADS_ROOT}/"):
        raise DownloadDiskError(f"Download save path must be {DOWNLOADS_ROOT} or a descendant: {path}")
    return path


def _allocated_share_bytes(root: str, root_stat: os.stat_result) -> int:
    """Count allocated bytes on the shared filesystem, including non-PILOT files."""
    blocks = root_stat.st_blocks
    directories = [root]
    counted_links: set[int] = set()
    while directories:
        try:
            with os.scandir(directories.pop()) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if info.st_dev != root_stat.st_dev:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        directories.append(entry.path)
                    elif info.st_nlink > 1:
                        if info.st_ino in counted_links:
                            continue
                        counted_links.add(info.st_ino)
                    blocks += info.st_blocks
        except FileNotFoundError:
            continue
    return blocks * 512


def get_download_disk_usage(config: AutomationConfig) -> tuple[str, shutil._ntuple_diskusage]:
    """Return disk usage for the configured /downloads save path, failing closed."""
    save_path = _validate_download_path(config.download.save_path)

    if not os.path.exists(save_path):
        raise DownloadDiskError(f"Download save path does not exist: {save_path}")
    if not os.path.isdir(save_path):
        raise DownloadDiskError(f"Download save path is not a directory: {save_path}")
    if not os.access(save_path, os.R_OK | os.X_OK):
        raise DownloadDiskError(f"Download save path is not readable: {save_path}")

    try:
        usage = shutil.disk_usage(save_path)
        if not PILOT_DISK_QUOTA_GB:
            return save_path, usage

        share_path = os.path.realpath(DOWNLOADS_ROOT)
        resolved_path = os.path.realpath(save_path)
        share_stat = os.stat(share_path)
        if (
            os.path.commonpath((share_path, resolved_path)) != share_path
            or os.stat(resolved_path).st_dev != share_stat.st_dev
        ):
            raise DownloadDiskError(f"Download save path is outside the quota filesystem: {save_path}")

        total = min(usage.total, PILOT_DISK_QUOTA_GB * 1024**3)
        if total <= 0:
            raise DownloadDiskError(f"Download quota has no usable capacity: {save_path}")
        used = _allocated_share_bytes(share_path, share_stat)
        free = min(usage.free, max(0, total - used))
        return save_path, usage._replace(total=total, used=used, free=free)
    except OSError as e:
        raise DownloadDiskError(f"Download disk usage cannot be measured for {save_path}: {e}") from e


def get_disk_usage_percent(config: AutomationConfig) -> Optional[float]:
    """
    Get current disk usage percentage.
    """
    try:
        save_path, usage = get_download_disk_usage(config)
        percent = (usage.used / usage.total) * 100
        logger.debug(f"Disk usage for {save_path}: {percent:.1f}% ({usage.used}/{usage.total})")
        return percent
    except DownloadDiskError as e:
        logger.error(f"Failed to get disk usage: {e}")
        return None
    except Exception as e:
        logger.error(f"Failed to get disk usage: {e}", exc_info=True)
        return None


def check_disk_space(config: AutomationConfig) -> bool:
    """
    Check if disk usage is below threshold.
    """
    try:
        _, usage = get_download_disk_usage(config)
        current = usage.used / usage.total
        threshold = config.download.disk_usage_threshold / 100

        if current >= threshold:
            logger.warning(
                f"Disk usage {current:.1%} >= threshold {threshold:.1%}, "
                f"skipping downloads"
            )
            return False

        logger.debug(f"Disk usage {current:.1%} < threshold {threshold:.1%}")
        return True
    except DownloadDiskError as e:
        logger.error(f"Failed to check disk space: {e}")
        return False
    except Exception as e:
        logger.error(f"Failed to check disk space: {e}")
        return False
