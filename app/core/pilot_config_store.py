"""
Pilot configuration persistence and migration helpers.
"""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from app.config import logger
from app.models import AutomationConfig, normalize_download_save_path

DATA_DIR = Path("/app/data")
CONFIG_PATH = DATA_DIR / "pilot.json"
AUTO_DELETE_PATH = DATA_DIR / "auto-delete.json"


def ensure_pilot_data_directory() -> None:
    """Check/create data directory with warning for Docker mount."""
    if not DATA_DIR.exists():
        logger.warning(
            "⚠️  /app/data directory not found! "
            "Please ensure docker-compose.yml mounts './data:/app/data' "
            "to persist configuration across restarts."
        )
        DATA_DIR.mkdir(parents=True, exist_ok=True)


def load_pilot_config() -> AutomationConfig:
    """Load persisted configuration, disabling automation if it cannot be read."""
    try:
        with CONFIG_PATH.open(encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            _migrate_pilot_config(data)
        config = AutomationConfig.model_validate(data)
        logger.info("Loaded pilot config from file")
    except FileNotFoundError:
        logger.info("Using default pilot config")
        config = AutomationConfig()
    except (OSError, ValueError, RecursionError) as exc:
        logger.error("Failed to load pilot config, disabling automation: %s", exc)
        config = AutomationConfig()
        config.download.enabled = False
        config.cleanup.enabled = False

    env_save_path = os.getenv("PILOT_SAVE_PATH")
    if env_save_path and not env_save_path.isspace():
        config.download.save_path = normalize_download_save_path(env_save_path)
        logger.info(f"Overriding save_path from env: {config.download.save_path}")

    return config


def save_pilot_config(config: AutomationConfig) -> None:
    """Persist config to JSON (no credentials)."""
    validated_config = AutomationConfig.model_validate(config.model_dump())
    _write_json_atomically(CONFIG_PATH, validated_config.model_dump())
    logger.info("Saved pilot config to file")


def load_auto_delete_enabled() -> bool:
    """Load the auto-delete setting, disabling it if persisted data is invalid."""
    try:
        with AUTO_DELETE_PATH.open(encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("enabled"), bool):
            raise ValueError("Expected a boolean auto-delete setting")
        return data["enabled"]
    except FileNotFoundError:
        return True
    except (OSError, ValueError, RecursionError) as exc:
        logger.error("Failed to load auto-delete setting, disabling auto-delete: %s", exc)
        return False


def save_auto_delete_enabled(enabled: bool) -> None:
    _write_json_atomically(AUTO_DELETE_PATH, {"enabled": enabled})


def _write_json_atomically(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as f:
            temp_path = Path(f.name)
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _migrate_pilot_config(data: dict) -> None:
    cleanup = data.get("cleanup")
    download = data.get("download")
    if isinstance(cleanup, dict) and "max_pilot_tasks_ratio" in cleanup:
        old_ratio = cleanup.pop("max_pilot_tasks_ratio")
        logger.info(
            "Migrated config: removed max_pilot_tasks_ratio=%s, "
            "will use elimination_ratio default",
            old_ratio,
        )

    if isinstance(download, dict):
        disk_val = download.get("disk_usage_threshold")
        if isinstance(disk_val, float) and 0 < disk_val < 1:
            download["disk_usage_threshold"] = int(disk_val * 100)
            logger.info(
                "Migrated disk_usage_threshold: %s -> %s",
                disk_val,
                download["disk_usage_threshold"],
            )

        rules = download.get("rules")
        if isinstance(rules, dict):
            if rules.get("weight_free_time") == 2.0 and rules.get("weight_seeders") == 1.0:
                rules["weight_free_time"] = 0.4
                rules["weight_seeders"] = 3.0
                logger.info(
                    "Migrated pilot scoring weights to demand-led defaults "
                    "(weight_free_time=0.4, weight_seeders=3.0)"
                )

    if isinstance(cleanup, dict):
        elim_val = cleanup.get("elimination_ratio")
        if isinstance(elim_val, float) and 0 < elim_val < 1:
            cleanup["elimination_ratio"] = int(elim_val * 100)
            logger.info(
                "Migrated elimination_ratio: %s -> %s",
                elim_val,
                cleanup["elimination_ratio"],
            )
