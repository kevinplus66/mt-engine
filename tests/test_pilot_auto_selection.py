from datetime import datetime

import pytest

import app.state as state
from app.config import BEIJING_TZ
from app.core import pilot as pilot_core
from app.core import rules as pilot_rules
from app.core.torrent import process_torrent
from app.models import AutomationConfig
from app.utils import parse_datetime


def _free_torrent(torrent_id: str) -> dict:
    return {
        "id": torrent_id,
        "name": torrent_id,
        "discount": "FREE",
        "remaining": {"hours": 12},
        "seeders": 1,
        "leechers": 100,
        "size": 1024,
    }


@pytest.mark.parametrize(
    "deadline",
    ["2026-12-07T04:00:00.125Z", "2026-12-07T12:00:00.125+08:00", "2026-12-07 12:00:00.125"],
)
def test_parse_datetime_normalizes_api_deadlines_to_beijing(deadline):
    parsed = parse_datetime(deadline)

    assert parsed.isoformat() == "2026-12-07T12:00:00.125000+08:00"


@pytest.mark.parametrize(
    ("deadline", "status", "hours"),
    [(None, "permanent", 999999), ("", "permanent", 999999), ("invalid", "expired", 0)],
)
def test_process_torrent_distinguishes_missing_and_invalid_deadlines(deadline, status, hours):
    torrent = process_torrent({"id": "test", "status": {"discountEndTime": deadline}}, "FREE")

    assert torrent["remaining"]["status"] == status
    assert torrent["remaining"]["hours"] == hours


@pytest.mark.parametrize(
    ("deadline", "cached_hours", "should_download"),
    [
        ("2026-12-07T03:59:00Z", 24, False),
        ("2026-12-07T06:00:00Z", 0, True),
        ("invalid", 999999, False),
    ],
)
def test_download_selection_recomputes_free_runway(monkeypatch, deadline, cached_hours, should_download):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 7, 12, tzinfo=BEIJING_TZ).astimezone(tz)

    monkeypatch.setattr(pilot_rules, "datetime", FixedDateTime)
    config = AutomationConfig()
    config.download.rules.min_size_gb = 1
    torrent = {
        **_free_torrent("window"),
        "size": 10 * 1024**3,
        "discount_end_time": deadline,
        "remaining": {"hours": cached_hours},
    }

    selected, _, reason = pilot_rules.RuleEngine(config).evaluate_download(torrent)

    assert selected is should_download
    if not should_download:
        assert reason == "FREE window already expired"


def test_download_selection_requires_transfer_time_plus_expiry_guard(monkeypatch):
    monkeypatch.setattr(pilot_rules, "ALERT_THRESHOLD_MINUTES", 120)
    config = AutomationConfig()
    config.download.rules.min_size_gb = 1
    config.download.rules.max_size_gb = 200

    # 120 GB (~1h transfer) + 120m guard (2h) + 0.5h margin = 3.5h required.
    # 121 minutes remaining would be deleted 1 minute after starting.
    short_runway = {
        **_free_torrent("short"),
        "size": 120 * 1024**3,
        "remaining": {"hours": 121 / 60},
    }
    selected, _, reason = pilot_rules.RuleEngine(config).evaluate_download(short_runway)
    assert selected is False
    assert "FREE" in reason

    sufficient_runway = {
        **_free_torrent("long"),
        "size": 120 * 1024**3,
        "remaining": {"hours": 4.0},
    }
    selected, _, _ = pilot_rules.RuleEngine(config).evaluate_download(sufficient_runway)
    assert selected is True


@pytest.mark.asyncio
async def test_run_download_cycle_selects_highest_score_when_slots_are_limited(monkeypatch):
    torrents = [
        _free_torrent("lower-score"),
        _free_torrent("highest-score"),
        _free_torrent("middle-score"),
    ]
    scores = {
        "lower-score": 1.0,
        "highest-score": 10.0,
        "middle-score": 5.0,
    }
    selected_ids = []
    selected_scores = []

    manager = pilot_core.PilotManager()
    manager.config = AutomationConfig()
    manager.config.download.max_active_tasks = 1
    manager.config.download.disk_usage_threshold = 95

    def evaluate_download(torrent, **_kwargs):
        score = scores[torrent["id"]]
        return True, score, f"score {score}"

    async def fake_download_torrent(torrent, sid, score):
        assert sid == "sid"
        selected_ids.append(torrent["id"])
        selected_scores.append(score)
        return True

    monkeypatch.setitem(state.cached_data, "torrents", torrents)
    monkeypatch.setitem(
        state.cached_data,
        "last_update",
        datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S"),
    )
    monkeypatch.setitem(state.cached_data, "error", None)
    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(
        pilot_core,
        "qb_get_torrents",
        lambda _sid, **_kwargs: _async_value([]),
    )
    monkeypatch.setattr(pilot_core, "check_disk_space", lambda _config: True)
    monkeypatch.setattr(
        manager,
        "_get_download_capacity_budget_bytes",
        lambda _tasks: 1024**4,
    )
    monkeypatch.setattr(manager.rule_engine, "evaluate_download", evaluate_download)
    monkeypatch.setattr(manager, "_download_torrent", fake_download_torrent)

    await manager.run_download_cycle(force=True)

    assert selected_ids == ["highest-score"]
    assert selected_scores == [scores["highest-score"]]
    assert "lower-score" not in selected_ids
    assert "middle-score" not in selected_ids
    assert manager.pending_downloads == set()


@pytest.mark.asyncio
async def test_run_download_cycle_skips_recently_cleaned_mteam_id(monkeypatch):
    selected_ids = []

    manager = pilot_core.PilotManager()
    manager.config = AutomationConfig()
    manager.config.download.max_active_tasks = 1
    manager.config.cleanup.recently_cleaned_cooldown_hours = 24
    manager.recently_cleaned_mteam_ids["recent"] = pilot_core.time.time()

    async def fake_download_torrent(torrent, sid, score):
        selected_ids.append(torrent["id"])
        return True

    monkeypatch.setitem(state.cached_data, "torrents", [_free_torrent("recent")])
    monkeypatch.setitem(
        state.cached_data,
        "last_update",
        datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S"),
    )
    monkeypatch.setitem(state.cached_data, "error", None)
    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(pilot_core, "qb_get_torrents", lambda _sid, **_kwargs: _async_value([]))
    monkeypatch.setattr(pilot_core, "check_disk_space", lambda _config: True)
    monkeypatch.setattr(manager, "_get_download_capacity_budget_bytes", lambda _tasks: 1024**4)
    monkeypatch.setattr(manager, "_download_torrent", fake_download_torrent)

    await manager.run_download_cycle(force=True)

    assert selected_ids == []
    assert manager.pending_downloads == set()


@pytest.mark.asyncio
async def test_pilot_cycle_defaults_to_download_before_cleanup(monkeypatch):
    calls = []

    class FakeManager:
        config = AutomationConfig()

        async def run_download_cycle(self):
            calls.append("download")

        async def run_cleanup_cycle(self):
            calls.append("cleanup")

    monkeypatch.setattr(pilot_core, "pilot_manager", FakeManager())

    await pilot_core.run_pilot_cycle_once()

    assert calls == ["download", "cleanup"]


@pytest.mark.asyncio
async def test_pilot_cycle_can_cleanup_before_download(monkeypatch):
    calls = []

    class FakeManager:
        config = AutomationConfig(cleanup_before_download=True)

        async def run_download_cycle(self):
            calls.append("download")

        async def run_cleanup_cycle(self):
            calls.append("cleanup")

    monkeypatch.setattr(pilot_core, "pilot_manager", FakeManager())

    await pilot_core.run_pilot_cycle_once()

    assert calls == ["cleanup", "download"]


async def _async_value(value):
    return value
