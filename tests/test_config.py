import importlib

import pytest

import app.config as config
from app.config import safe_int


def test_refresh_interval_lower_bound_is_300():
    assert safe_int("60", 300, min_val=300, max_val=86400) == 300


def test_refresh_interval_accepts_longer_stable_interval():
    assert safe_int("900", 300, min_val=300, max_val=86400) == 900


def test_invalid_refresh_interval_uses_default():
    assert safe_int("not-a-number", 300, min_val=300, max_val=86400) == 300


def test_default_mteam_pacing_is_conservative(monkeypatch):
    for key in (
        "REFRESH_INTERVAL",
        "FREE_REFRESH_FAILURE_BACKOFF_SECONDS",
        "MEDIA_WALL_REFRESH_FAILURE_BACKOFF_SECONDS",
        "API_DELAY",
        "MTEAM_PROACTIVE_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)

    try:
        reloaded = importlib.reload(config)

        assert reloaded.REFRESH_INTERVAL == 900
        assert reloaded.FREE_REFRESH_FAILURE_BACKOFF_SECONDS == 7200
        assert reloaded.MEDIA_WALL_REFRESH_FAILURE_BACKOFF_SECONDS == 7200
        assert reloaded.API_DELAY == 6
        assert reloaded.MTEAM_PROACTIVE_ENABLED is True
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_api_delay_still_has_safety_floor(monkeypatch):
    monkeypatch.setenv("API_DELAY", "2")

    try:
        reloaded = importlib.reload(config)

        assert reloaded.API_DELAY == 3
    finally:
        monkeypatch.undo()
        importlib.reload(config)


def test_mteam_proactive_flag_can_disable_background_access(monkeypatch):
    monkeypatch.setenv("MTEAM_PROACTIVE_ENABLED", "false")

    try:
        reloaded = importlib.reload(config)

        assert reloaded.MTEAM_PROACTIVE_ENABLED is False
    finally:
        monkeypatch.undo()
        importlib.reload(config)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 30), ("45", 45), ("1", 5), ("241", 240), ("invalid", 30)],
)
def test_alert_threshold_environment(monkeypatch, value, expected):
    with monkeypatch.context() as env:
        if value is None:
            env.delenv("ALERT_THRESHOLD_MINUTES", raising=False)
        else:
            env.setenv("ALERT_THRESHOLD_MINUTES", value)
        try:
            assert importlib.reload(config).ALERT_THRESHOLD_MINUTES == expected
        finally:
            env.undo()
            importlib.reload(config)
