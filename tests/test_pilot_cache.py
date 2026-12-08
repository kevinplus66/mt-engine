from datetime import datetime, timedelta

import pytest

import app.state as state
from app.config import BEIJING_TZ
from app.core import pilot_cache
from app.models import AutomationConfig


@pytest.fixture(autouse=True)
def reset_cached_data():
    original = state.cached_data.copy()
    state.cached_data.clear()
    state.cached_data.update({"torrents": [], "categories": [], "last_update": None, "error": None})

    yield

    state.cached_data.clear()
    state.cached_data.update(original)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cache_state", "expected_reason"),
    [
        pytest.param({"last_update": None, "error": None}, "missing timestamp", id="missing-timestamp"),
        pytest.param({"last_update": None, "error": "upstream failed"}, "cached error", id="cached-error"),
        pytest.param({"last_update": "2000-01-01 00:00:00", "error": None}, "stale timestamp", id="stale-timestamp"),
    ],
)
async def test_manual_only_mode_refuses_stale_pilot_cache_without_fetching_mteam(
    monkeypatch, cache_state, expected_reason
):
    """Manual-only mode must fail closed instead of refreshing M-Team for PILOT."""
    calls = []

    async def fail_if_called():
        calls.append("fetch_all_free_torrents")
        raise AssertionError(f"unexpected guarded refresh for {expected_reason}")

    config = AutomationConfig()
    config.download.interval_seconds = 300
    state.cached_data.update(cache_state)

    monkeypatch.setattr(pilot_cache, "MTEAM_PROACTIVE_ENABLED", False)
    import app.core.torrent as torrent_core

    monkeypatch.setattr(torrent_core, "fetch_all_free_torrents", fail_if_called)

    assert await pilot_cache.ensure_download_cache_fresh(config) is False
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("age_seconds", [300, 600, 960])
async def test_pilot_reuses_cache_across_download_cycles(monkeypatch, age_seconds):
    config = AutomationConfig()
    config.download.interval_seconds = 300
    state.cached_data["last_update"] = (
        datetime.now(BEIJING_TZ) - timedelta(seconds=age_seconds)
    ).strftime("%Y-%m-%d %H:%M:%S")
    monkeypatch.setattr(pilot_cache, "REFRESH_INTERVAL", 900)
    monkeypatch.setattr(pilot_cache, "MTEAM_PROACTIVE_ENABLED", False)

    assert await pilot_cache.ensure_download_cache_fresh(config) is True


@pytest.mark.asyncio
async def test_forced_pilot_cache_refresh_passes_force_to_free_refresh(monkeypatch):
    """A guarded refresh preserves the caller's explicit force flag."""
    calls = []
    config = AutomationConfig()
    config.download.interval_seconds = 300
    stale_for_pilot = datetime.now(BEIJING_TZ).replace(tzinfo=None) - timedelta(seconds=3721)
    state.cached_data.update(
        {
            "last_update": stale_for_pilot.strftime("%Y-%m-%d %H:%M:%S"),
            "error": None,
        }
    )

    async def fake_fetch_all_free_torrents(*, force_refresh=False):
        calls.append(force_refresh)
        state.cached_data.update(
            {
                "last_update": datetime.now(BEIJING_TZ)
                .replace(tzinfo=None)
                .strftime("%Y-%m-%d %H:%M:%S"),
                "error": None,
            }
        )
        return state.cached_data

    monkeypatch.setattr(pilot_cache, "MTEAM_PROACTIVE_ENABLED", True)
    monkeypatch.setattr(pilot_cache, "REFRESH_INTERVAL", 3600)
    import app.core.torrent as torrent_core

    monkeypatch.setattr(torrent_core, "fetch_all_free_torrents", fake_fetch_all_free_torrents)

    assert await pilot_cache.ensure_download_cache_fresh(config, force_refresh=True) is True
    assert calls == [True]


@pytest.mark.asyncio
async def test_manual_only_mode_allows_pilot_to_use_fresh_existing_cache(monkeypatch):
    """Manual-only mode blocks proactive refresh, not decisions from an already-fresh cache."""
    config = AutomationConfig()
    config.download.interval_seconds = 300
    state.cached_data.update(
        {
            "last_update": datetime.now(BEIJING_TZ).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S"),
            "error": None,
        }
    )

    monkeypatch.setattr(pilot_cache, "MTEAM_PROACTIVE_ENABLED", False)

    assert await pilot_cache.ensure_download_cache_fresh(config) is True
