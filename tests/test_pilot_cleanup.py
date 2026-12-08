import os
import shutil
import time
from types import SimpleNamespace
from typing import Optional

import pytest
from httpx import Response

from app.core import pilot as pilot_core
from app.core import pilot_cleanup
from app.core import pilot_disk
from app.core import rules as pilot_rules
from app.models import AutomationConfig
from app.routes import pilot as pilot_routes
from app.services import qbittorrent as qb

def _task(
    hash_: str,
    *,
    tags: str = "PILOT",
    progress: float = 1.0,
    seeding_time: int = 7200,
    ratio: float = 2.0,
    seeders: int = 10,
    leechers: int = 10,
    added_on: Optional[float] = None,
    speed: float = 500.0,
    score: float = 1.0,
    save_path: str = "/downloads/mt_free_farm",
) -> dict:
    return {
        "hash": hash_,
        "name": hash_,
        "tags": tags,
        "progress": progress,
        "seeding_time": seeding_time,
        "ratio": ratio,
        "num_complete": seeders,
        "num_incomplete": leechers,
        "added_on": time.time() if added_on is None else added_on,
        "speed": speed,
        "score": score,
        "uploaded": 0,
        "size": 100 * 1024**3,
        "dlspeed": 0,
        "state": "downloading" if progress < 1.0 else "uploading",
        "save_path": save_path,
    }


def _manager() -> pilot_core.PilotManager:
    manager = pilot_core.PilotManager()
    manager.config = AutomationConfig()
    manager.rule_engine = pilot_rules.RuleEngine(manager.config)
    manager.cleanup_tracker.cleanup_upload_history = lambda active_hashes: None
    manager.cleanup_tracker.get_sliding_window_speed = (
        lambda task, window_minutes=30, *, record=True: float(task["speed"])
    )
    manager.cleanup_tracker.calculate_cleanup_score = (
        lambda task, avg_speed_kbps: task["score"]
    )
    return manager


@pytest.mark.asyncio
@pytest.mark.parametrize("query_result", ["empty", "torrent_failure", "tracker_failure"])
async def test_download_cycle_uses_one_torrent_snapshot_and_fails_closed(monkeypatch, query_result):
    manager = _manager()
    calls = []
    downloads = []
    candidate = {"id": "123", "size": 10, "remaining": {"hours": 24}}

    async def fake_query(_sid, endpoint, **_kwargs):
        calls.append(endpoint)
        if endpoint == "api/v2/torrents/info":
            if query_result == "torrent_failure":
                return Response(503)
            if query_result == "empty":
                return Response(200, json=[])
            return Response(200, json=[{"hash": "a" * 40, "tags": "PILOT"}])
        return Response(503)

    async def fake_download(torrent, _sid, _score):
        downloads.append(torrent["id"])
        return True

    monkeypatch.setattr(qb, "_get_qb_with_retry", fake_query)
    monkeypatch.setattr(pilot_core, "check_disk_space", lambda _config: True)
    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(pilot_core, "ensure_download_cache_fresh", lambda *_args, **_kw: _async_value(True))
    monkeypatch.setitem(pilot_core.state.cached_data, "torrents", [candidate])
    monkeypatch.setattr(manager, "_get_download_capacity_budget_bytes", lambda _tasks: 100)
    monkeypatch.setattr(manager, "_download_torrent", fake_download)
    monkeypatch.setattr(manager.rule_engine, "evaluate_download", lambda _task: (True, 1, "eligible"))

    await manager.run_download_cycle(force=True)

    expected_calls = ["api/v2/torrents/info"]
    if query_result == "tracker_failure":
        expected_calls.append("api/v2/torrents/trackers")
    assert calls == expected_calls
    assert downloads == (["123"] if query_result == "empty" else [])


@pytest.mark.asyncio
async def test_cleanup_cycle_aborts_on_torrent_query_failure(monkeypatch, caplog):
    manager = _manager()
    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(qb, "_get_qb_with_retry", lambda *_: _async_value(Response(503)))

    def unexpected_cleanup(_task):
        pytest.fail("Cleanup must stop after a failed qB query")

    monkeypatch.setattr(manager.rule_engine, "evaluate_cleanup", unexpected_cleanup)
    await manager.run_cleanup_cycle(force=True)
    assert "Cleanup cycle skipped: Failed to query qBittorrent torrents" in caplog.text
    assert manager.total_cleanups == 0


@pytest.mark.parametrize(
    ("task", "expected"),
    [
        ({"size": 40, "downloaded": 12, "amount_left": 18}, 18),
        ({"size": 40, "downloaded": 12, "amount_left": 0}, 0),
        ({"size": 40, "downloaded": 12}, 28),
        ({"size": 40, "downloaded": 45}, 0),
    ],
)
def test_torrent_remaining_prefers_qb_amount_left(task, expected):
    assert pilot_core._torrent_remaining_bytes(task) == expected


@pytest.mark.parametrize("quota_gib", [0, 4096, 60 * 1024])
def test_download_budget_uses_optional_share_quota(monkeypatch, tmp_path, quota_gib):
    gib = 1024**3
    share = tmp_path / "downloads"
    farm = share / "farm"
    farm.mkdir(parents=True)
    farm_file = farm / "torrent.bin"
    farm_file.write_bytes(b"x" * 8192)
    os.link(farm_file, share / "hardlink.bin")
    other_file = share / "other.bin"
    with other_file.open("wb") as out:
        out.write(b"x" * 8192)
        out.truncate(gib)

    manager = _manager()
    manager.config.download.save_path = str(farm)
    manager.config.download.disk_usage_threshold = 90
    free_gib = 40 * 1024 if quota_gib == 4096 else 2 * 1024
    fs_usage = shutil._ntuple_diskusage(42 * 1024 * gib, (42 * 1024 - free_gib) * gib, free_gib * gib)
    monkeypatch.setattr(pilot_disk, "DOWNLOADS_ROOT", str(share))
    monkeypatch.setattr(pilot_disk, "PILOT_DISK_QUOTA_GB", quota_gib)
    monkeypatch.setattr(pilot_core, "PILOT_DISK_QUOTA_GB", quota_gib)
    monkeypatch.setattr(pilot_disk.shutil, "disk_usage", lambda _path: fs_usage)
    monkeypatch.setattr(pilot_core, "_task_is_on_downloads_filesystem", lambda _task, _path: True)

    _, usage = pilot_disk.get_download_disk_usage(manager.config)
    if quota_gib:
        assert usage.total == min(fs_usage.total, quota_gib * gib)
        assert usage.used == sum(p.stat().st_blocks for p in (share, farm, farm_file, other_file)) * 512
        assert usage.free == min(fs_usage.free, usage.total - usage.used)
    else:
        assert usage == fs_usage

    projection = manager.get_download_projection([{"progress": 0.25, "amount_left": 5 * gib}])
    headroom = usage.total * 90 // 100 - usage.used
    if quota_gib:
        headroom = min(headroom, fs_usage.free)
    assert projection["current_disk_usage_percent"] == pytest.approx(usage.used / usage.total * 100)
    assert projection["active_download_remaining_bytes"] == 5 * gib
    assert projection["download_budget_bytes"] == headroom - 5 * gib


@pytest.mark.asyncio
async def test_notpilot_tag_does_not_count_or_delete(monkeypatch):
    task = _task(
        "notpilot",
        tags="NOTPILOT",
        ratio=3.0,
        seeders=0,
        leechers=0,
    )
    deleted = []

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    assert not pilot_core.has_pilot_tag("NOTPILOT")
    assert pilot_core.has_pilot_tag("RADAR, PILOT")

    manager = _manager()
    manager.config.cleanup.min_seed_time_hours = 0
    manager.config.cleanup.min_current_users = 1
    manager.config.cleanup.elimination_ratio = 0
    manager.rule_engine = pilot_rules.RuleEngine(manager.config)

    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(pilot_core, "qb_get_torrents", lambda _sid, **_kwargs: _async_value([task]))
    monkeypatch.setattr(pilot_core, "qb_delete_torrent", fake_delete)

    await manager.run_cleanup_cycle(force=True)

    monkeypatch.setattr(pilot_routes, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(pilot_routes, "qb_get_torrents", lambda _sid: _async_value([task]))
    monkeypatch.setattr(
        pilot_routes.pilot_manager,
        "get_download_projection",
        lambda _tasks: {
            "disk_usage_percent": 0,
            "current_disk_usage_percent": 0,
            "projected_disk_usage_percent": 0,
            "active_download_remaining_bytes": 0,
            "download_budget_bytes": 0,
            "disk_usage_threshold_percent": pilot_routes.pilot_manager.config.download.disk_usage_threshold,
        },
    )

    stats = await pilot_routes.get_stats()

    assert stats["active_tasks"] == 0
    assert deleted == []


def test_sonar_cleanup_candidate_requires_pilot_path_and_no_radar_tag():
    config = AutomationConfig()
    config.download.save_path = "/downloads/mt_free_farm"

    cases = [
        (
            "sonar under pilot path",
            _task("sonar-safe", tags="声呐做种", save_path="/downloads/mt_free_farm/manual"),
            True,
        ),
        (
            "sonar outside pilot path",
            _task("sonar-outside", tags="声呐做种", save_path="/downloads/manual"),
            False,
        ),
        (
            "radar mixed with sonar and pilot",
            _task("radar-mixed", tags="PILOT, 声呐做种, 雷达下载"),
            False,
        ),
    ]

    for _name, task, expected in cases:
        assert pilot_core.is_pilot_cleanup_candidate(task, config) is expected


@pytest.mark.asyncio
async def test_cleanup_cycle_deletes_low_speed_sonar_but_not_radar_or_out_of_path(monkeypatch):
    sonar_low = _task("sonar-low", tags="声呐做种", speed=100.0, score=0.1)
    radar_mixed = _task("radar-mixed", tags="PILOT, 声呐做种, 雷达下载", speed=100.0, score=0.0)
    sonar_outside = _task(
        "sonar-outside",
        tags="声呐做种",
        speed=100.0,
        score=0.0,
        save_path="/downloads/manual",
    )
    deleted = []

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    manager = _manager()
    manager.config.download.save_path = "/downloads/mt_free_farm"
    manager.config.cleanup.min_seed_time_hours = 1
    manager.config.cleanup.min_share_ratio = 0
    manager.config.cleanup.min_current_users = 0
    manager.config.cleanup.min_upload_speed_kbps = 200
    manager.config.cleanup.elimination_ratio = 0
    manager.config.cleanup.disk_pressure_elimination_ratio = 0
    manager.rule_engine = pilot_rules.RuleEngine(manager.config)

    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(
        pilot_core,
        "qb_get_torrents",
        lambda _sid, **_kwargs: _async_value([sonar_low, radar_mixed, sonar_outside]),
    )
    monkeypatch.setattr(pilot_core, "qb_delete_torrent", fake_delete)

    await manager.run_cleanup_cycle(force=True)

    assert deleted == [("sonar-low", "sid", True)]


@pytest.mark.asyncio
async def test_dry_run_previews_sonar_cleanup_only_when_isolated_to_pilot_path(monkeypatch):
    original_config = pilot_routes.pilot_manager.config
    original_rule_engine = pilot_routes.pilot_manager.rule_engine

    config = AutomationConfig()
    config.download.save_path = "/downloads/mt_free_farm"
    config.cleanup.min_seed_time_hours = 1
    config.cleanup.min_share_ratio = 0
    config.cleanup.min_current_users = 0
    config.cleanup.min_upload_speed_kbps = 200
    config.cleanup.elimination_ratio = 0
    config.cleanup.disk_pressure_elimination_ratio = 0

    sonar_low = _task("sonar-low", tags="声呐做种", speed=100.0, score=0.1)
    radar_mixed = _task("radar-mixed", tags="PILOT, 声呐做种, 雷达下载", speed=100.0, score=0.0)
    sonar_outside = _task(
        "sonar-outside",
        tags="声呐做种",
        speed=100.0,
        score=0.0,
        save_path="/downloads/manual",
    )
    tasks = [sonar_low, radar_mixed, sonar_outside]

    def fake_get_speed(task, window_minutes=30, *, record=True):
        assert record is False
        return float(task["speed"])

    try:
        pilot_routes.pilot_manager.config = config
        pilot_routes.pilot_manager.rule_engine = pilot_rules.RuleEngine(config)
        monkeypatch.setattr(
            pilot_routes.pilot_manager.cleanup_tracker,
            "cleanup_upload_history",
            lambda active_hashes: None,
        )
        monkeypatch.setattr(
            pilot_routes.pilot_manager.cleanup_tracker,
            "get_sliding_window_speed",
            fake_get_speed,
        )
        monkeypatch.setattr(
            pilot_routes.pilot_manager.cleanup_tracker,
            "calculate_cleanup_score",
            lambda task, avg_speed_kbps: task["score"],
        )
        monkeypatch.setattr(
            pilot_routes.state,
            "cached_data",
            {"torrents": [], "error": None, "last_update": "fresh"},
        )
        monkeypatch.setattr(pilot_routes, "qb_login", lambda: _async_value("sid"))
        monkeypatch.setattr(
            pilot_routes,
            "qb_get_existing_mteam_ids",
            lambda _sid: _async_value(set()),
        )
        monkeypatch.setattr(
            pilot_routes,
            "qb_get_torrents",
            lambda _sid: _async_value(tasks),
        )
        monkeypatch.setattr(
            pilot_routes.pilot_manager,
            "get_download_projection",
            lambda _tasks: {
                "disk_usage_percent": 0,
                "current_disk_usage_percent": 0,
                "projected_disk_usage_percent": 0,
                "active_download_remaining_bytes": 0,
                "download_budget_bytes": 0,
                "disk_usage_threshold_percent": 90,
            },
        )

        result = await pilot_routes.dry_run()

        assert [candidate["hash"] for candidate in result["cleanup_candidates"]] == ["sonar-low"]
        candidate = result["cleanup_candidates"][0]
        assert candidate["avg_speed_kbps"] == 100.0
        assert candidate["phase"] == "speed"
        assert candidate["reason"] == "Low speed: 100.0 KB/s (30min avg)"
    finally:
        pilot_routes.pilot_manager.config = original_config
        pilot_routes.pilot_manager.rule_engine = original_rule_engine


def test_near_expiry_free_torrent_is_not_download_candidate():
    config = AutomationConfig()
    config.download.rules.min_size_gb = 1
    config.download.rules.max_seeders = 0
    config.download.rules.min_leechers = 0
    engine = pilot_rules.RuleEngine(config)
    torrent = {
        "id": "near-expiry",
        "name": "Near Expiry",
        "size": 10 * 1024**3,
        "discount": "FREE",
        "remaining": {"hours": (pilot_rules.ALERT_THRESHOLD_MINUTES - 1) / 60},
        "seeders": 1,
        "leechers": 100,
    }

    should_download, _score, reason = engine.evaluate_download(torrent)

    assert should_download is False
    assert "FREE ends" in reason


def test_permanent_free_torrent_without_end_time_can_still_be_candidate():
    config = AutomationConfig()
    config.download.rules.min_size_gb = 1
    config.download.rules.max_seeders = 0
    config.download.rules.min_leechers = 0
    engine = pilot_rules.RuleEngine(config)
    torrent = {
        "id": "permanent-free",
        "name": "Permanent Free",
        "size": 10 * 1024**3,
        "discount": "FREE",
        "discount_end_time": None,
        "seeders": 1,
        "leechers": 100,
    }

    should_download, _score, reason = engine.evaluate_download(torrent)

    assert should_download is True
    assert reason.startswith("Score:")


def test_zero_seeder_torrent_is_not_download_candidate():
    config = AutomationConfig()
    config.download.rules.min_size_gb = 1
    config.download.rules.max_seeders = 0
    config.download.rules.min_leechers = 0
    engine = pilot_rules.RuleEngine(config)
    torrent = {
        "id": "dead-free",
        "name": "Dead Free",
        "size": 10 * 1024**3,
        "discount": "FREE",
        "discount_end_time": None,
        "seeders": 0,
        "leechers": 100,
    }

    should_download, _score, reason = engine.evaluate_download(torrent)

    assert should_download is False
    assert reason == "Seeders 0 <= 0"


def test_upload_window_score_prefers_scarce_demand_over_crowded_pool():
    config = AutomationConfig()
    rules = config.download.rules
    rules.min_size_gb = 1
    rules.max_seeders = 0
    rules.min_leechers = 0
    rules.weight_size = 0
    rules.weight_free_time = 0
    rules.weight_age = 0
    rules.prefer_scarce_upload_window = True

    base = {
        "size": 20 * 1024**3,
        "discount": "FREE",
        "discount_end_time": None,
        "created_date": "2026-07-01 00:00:00",
    }
    scarce = {**base, "seeders": 5, "leechers": 60}
    crowded = {**base, "seeders": 300, "leechers": 300}

    assert pilot_rules.calculate_score(scarce, rules) > pilot_rules.calculate_score(crowded, rules)


def test_low_upload_window_torrent_is_not_download_candidate():
    config = AutomationConfig()
    config.download.rules.min_size_gb = 1
    config.download.rules.min_leechers = 30
    config.download.rules.max_seeders = 200
    config.download.rules.prefer_scarce_upload_window = True
    config.download.rules.min_upload_window_score = 0.08
    engine = pilot_rules.RuleEngine(config)
    torrent = {
        "id": "low-window",
        "name": "Low Window",
        "size": 46 * 1024**3,
        "discount": "FREE",
        "discount_end_time": None,
        "seeders": 152,
        "leechers": 58,
    }

    should_download, _score, reason = engine.evaluate_download(torrent)

    assert should_download is False
    assert "Upload window" in reason


def test_low_user_below_ratio_target_is_protected():
    config = AutomationConfig()
    config.cleanup.min_seed_time_hours = 0
    config.cleanup.min_share_ratio = 2.0
    config.cleanup.min_current_users = 10
    engine = pilot_rules.RuleEngine(config)

    should_delete, reason = engine.evaluate_cleanup(
        _task("low-ratio-low-users", ratio=1.0, seeders=0, leechers=0),
    )

    assert should_delete is False
    assert reason.startswith("Protected: ratio")


@pytest.mark.parametrize(
    ("min_ratio", "ratio", "should_delete", "reason_prefix"),
    [
        (0.0, 0.99, False, "H&R:"),
        (0.0, 1.0, True, "Safe low activity: ratio 1.00 >= 1.00"),
        (2.0, 1.1, False, "H&R:"),
        (2.0, 2.0, True, "Safe low activity: ratio 2.00 >= 2.00"),
    ],
)
def test_ratio_safe_low_activity_seed_requires_early_cleanup_ratio(
    min_ratio, ratio, should_delete, reason_prefix
):
    config = AutomationConfig()
    config.cleanup.min_seed_time_hours = 4
    config.cleanup.min_share_ratio = min_ratio
    config.cleanup.min_current_users = 5
    config.cleanup.min_upload_speed_kbps = 200
    config.cleanup.require_low_upload_speed_for_activity_cleanup = True
    config.cleanup.use_connected_peers_for_activity = True
    config.cleanup.allow_ratio_safe_early_cleanup = True
    engine = pilot_rules.RuleEngine(config)
    task = _task(
        "ratio-safe-low-activity",
        seeding_time=30 * 60,
        ratio=ratio,
        seeders=200,
        leechers=200,
    )
    task["num_seeds"] = 0
    task["num_leechs"] = 2
    task["upspeed"] = 10 * 1024

    delete, reason = engine.evaluate_cleanup(task)

    assert delete is should_delete
    assert reason.startswith(reason_prefix)


def test_ratio_safe_low_activity_seed_keeps_hnr_by_default():
    config = AutomationConfig()
    config.cleanup.min_seed_time_hours = 4
    config.cleanup.min_current_users = 5
    config.cleanup.min_upload_speed_kbps = 200
    config.cleanup.use_connected_peers_for_activity = True
    engine = pilot_rules.RuleEngine(config)
    task = _task(
        "ratio-safe-low-activity",
        seeding_time=30 * 60,
        ratio=1.1,
        seeders=200,
        leechers=200,
    )
    task["num_seeds"] = 0
    task["num_leechs"] = 2
    task["upspeed"] = 10 * 1024

    should_delete, reason = engine.evaluate_cleanup(task)

    assert should_delete is False
    assert reason.startswith("H&R:")


def test_low_ratio_low_activity_seed_still_keeps_hnr_protection():
    config = AutomationConfig()
    config.cleanup.min_seed_time_hours = 4
    config.cleanup.min_current_users = 5
    config.cleanup.min_upload_speed_kbps = 200
    engine = pilot_rules.RuleEngine(config)
    task = _task(
        "low-ratio-low-activity",
        seeding_time=30 * 60,
        ratio=0.9,
        seeders=200,
        leechers=200,
    )
    task["num_seeds"] = 0
    task["num_leechs"] = 2
    task["upspeed"] = 10 * 1024

    should_delete, reason = engine.evaluate_cleanup(task)

    assert should_delete is False
    assert reason.startswith("H&R:")


def test_low_connected_users_do_not_delete_fast_uploader():
    config = AutomationConfig()
    config.cleanup.min_seed_time_hours = 0
    config.cleanup.min_current_users = 5
    config.cleanup.min_upload_speed_kbps = 200
    config.cleanup.require_low_upload_speed_for_activity_cleanup = True
    config.cleanup.use_connected_peers_for_activity = True
    engine = pilot_rules.RuleEngine(config)
    task = _task(
        "fast-low-connected",
        seeding_time=5 * 3600,
        ratio=1.1,
        seeders=200,
        leechers=200,
    )
    task["num_seeds"] = 0
    task["num_leechs"] = 2
    task["upspeed"] = 2 * 1024 * 1024

    should_delete, reason = engine.evaluate_cleanup(task)

    assert should_delete is False
    assert reason == "Eligible for Phase 2"


@pytest.mark.parametrize("disable_speed_protection", [False, True])
def test_low_tracker_users_protect_fast_uploader_by_default(disable_speed_protection):
    config = AutomationConfig()
    config.cleanup.min_seed_time_hours = 0
    config.cleanup.min_current_users = 5
    config.cleanup.min_upload_speed_kbps = 200
    if disable_speed_protection:
        config.cleanup.require_low_upload_speed_for_activity_cleanup = False
    engine = pilot_rules.RuleEngine(config)
    task = _task(
        "low-tracker-fast",
        seeding_time=5 * 3600,
        ratio=1.1,
        seeders=1,
        leechers=1,
    )
    task["upspeed"] = 2 * 1024 * 1024

    should_delete, reason = engine.evaluate_cleanup(task)

    assert should_delete is disable_speed_protection
    if disable_speed_protection:
        assert reason.startswith("Low activity: tracker users=2")
    else:
        assert reason == "Eligible for Phase 2"


def test_low_connected_users_are_ignored_by_default():
    config = AutomationConfig()
    config.cleanup.min_seed_time_hours = 0
    config.cleanup.min_current_users = 5
    config.cleanup.min_upload_speed_kbps = 200
    engine = pilot_rules.RuleEngine(config)
    task = _task(
        "low-connected-high-tracker",
        seeding_time=5 * 3600,
        ratio=1.1,
        seeders=200,
        leechers=200,
    )
    task["num_seeds"] = 0
    task["num_leechs"] = 2
    task["upspeed"] = 10 * 1024

    should_delete, reason = engine.evaluate_cleanup(task)

    assert should_delete is False
    assert reason == "Eligible for Phase 2"


def test_active_download_past_max_time_is_not_zombie_deleted():
    config = AutomationConfig()
    config.cleanup.max_download_time_hours = 12
    engine = pilot_rules.RuleEngine(config)
    task = _task(
        "active-download",
        progress=0.5,
        added_on=time.time() - 13 * 3600,
    )
    task["dlspeed"] = 1024

    should_delete, reason = engine.evaluate_cleanup(task)

    assert should_delete is False
    assert reason.startswith("Downloading active")


def test_stalled_download_past_max_time_is_zombie_deleted():
    config = AutomationConfig()
    config.cleanup.max_download_time_hours = 12
    engine = pilot_rules.RuleEngine(config)
    task = _task(
        "stalled-download",
        progress=0.5,
        added_on=time.time() - 13 * 3600,
    )

    should_delete, reason = engine.evaluate_cleanup(task)

    assert should_delete is True
    assert reason.startswith("Zombie download")


@pytest.mark.parametrize(
    ("download_speed", "should_delete", "reason_prefix"),
    [(0, True, "Dead download"), (1024, False, "Downloading:")],
)
def test_dead_seed_download_requires_zero_download_speed(download_speed, should_delete, reason_prefix):
    config = AutomationConfig()
    config.cleanup.dead_seed_minutes = 30
    config.cleanup.max_download_time_hours = 12
    engine = pilot_rules.RuleEngine(config)
    task = _task(
        "dead-download",
        progress=0.1,
        seeders=0,
        leechers=0,
        added_on=time.time() - 31 * 60,
        ratio=0.0,
    )
    task["dlspeed"] = download_speed

    delete, reason = engine.evaluate_cleanup(task)

    assert delete is should_delete
    assert reason.startswith(reason_prefix)


def test_sliding_speed_requires_minimum_observation_span(monkeypatch):
    tracker = pilot_cleanup.PilotCleanupTracker()
    task = _task("new-seed")
    sample_times = iter([1000, 1300, 2349, 2350])
    monkeypatch.setattr(pilot_cleanup, "time", SimpleNamespace(time=lambda: next(sample_times)))

    assert tracker.get_sliding_window_speed(task) == -1
    assert tracker.get_sliding_window_speed(task) == -1
    assert tracker.get_sliding_window_speed(task) == -1
    assert tracker.get_sliding_window_speed(task) == 0


def test_sliding_speed_keeps_sample_before_window_cutoff(monkeypatch):
    tracker = pilot_cleanup.PilotCleanupTracker()
    task = _task("sparse-samples")
    sample_times = iter([1000, 1300, 3101, 3401])
    monkeypatch.setattr(pilot_cleanup, "time", SimpleNamespace(time=lambda: next(sample_times)))

    assert tracker.get_sliding_window_speed(task) == -1
    assert tracker.get_sliding_window_speed(task) == -1
    task["uploaded"] = 1801 * 1024
    assert tracker.get_sliding_window_speed(task) == 1
    assert tracker.upload_history[task["hash"]][0] == (1300, 0)
    task["uploaded"] = 2101 * 1024
    assert tracker.get_sliding_window_speed(task, record=False) == 1
    assert len(tracker.upload_history[task["hash"]]) == 2


def test_cleanup_score_distinguishes_fast_uploaders():
    tracker = pilot_cleanup.PilotCleanupTracker()
    task = _task("upload-score")

    assert tracker.calculate_cleanup_score(task, 50000) > (
        tracker.calculate_cleanup_score(task, 1000) + 0.2
    )
    assert tracker.calculate_cleanup_score(task, -1) == tracker.calculate_cleanup_score(task, 0)


def test_negative_swarm_counts_are_unknown_not_low_users():
    config = AutomationConfig()
    config.cleanup.min_seed_time_hours = 0
    config.cleanup.min_current_users = 5
    engine = pilot_rules.RuleEngine(config)
    task = _task("unknown-swarm", progress=1.0, seeders=-1, leechers=-1)

    should_delete, reason = engine.evaluate_cleanup(task)

    assert should_delete is False
    assert reason == "Eligible for Phase 2"


def test_large_free_torrent_requires_size_scaled_runway():
    config = AutomationConfig()
    config.download.rules.min_size_gb = 1
    config.download.rules.max_seeders = 0
    config.download.rules.min_leechers = 1
    engine = pilot_rules.RuleEngine(config)
    torrent = {
        "id": "large-short-free",
        "name": "Large Short Free",
        "size": 240 * 1024**3,
        "discount": "FREE",
        "remaining": {"hours": 1.0},
        "seeders": 1,
        "leechers": 100,
    }

    should_download, _score, reason = engine.evaluate_download(torrent)

    assert should_download is False
    assert "FREE runway" in reason


@pytest.mark.asyncio
async def test_download_cycle_rejects_high_seeder_candidate(monkeypatch):
    manager = _manager()
    manager.config.download.max_active_tasks = 2
    manager.config.download.rules.min_size_gb = 1
    manager.config.download.rules.min_leechers = 70
    manager.config.download.rules.max_seeders = 10
    manager.rule_engine = pilot_rules.RuleEngine(manager.config)
    monkeypatch.setattr(
        manager, "_get_download_capacity_budget_bytes", lambda _tasks: 1024**4
    )
    torrent = {
        "id": "high-seeder-demand-gap",
        "name": "High Seeder Demand Gap",
        "size": 20 * 1024**3,
        "discount": "FREE",
        "discount_end_time": None,
        "remaining": {"hours": 24},
        "seeders": 40,
        "leechers": 120,
    }
    monkeypatch.setattr(
        pilot_core.state,
        "cached_data",
        {"torrents": [torrent], "error": None, "last_update": "fresh"},
    )
    monkeypatch.setattr(pilot_core, "check_disk_space", lambda _config: True)
    monkeypatch.setattr(
        pilot_core,
        "ensure_download_cache_fresh",
        lambda _config, **_kwargs: _async_value(True),
    )
    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(pilot_core, "qb_get_torrents", lambda _sid, **_kwargs: _async_value([]))
    downloaded = []

    async def fake_download(torrent_arg, sid, score):
        downloaded.append((torrent_arg["id"], sid, score))
        return True

    monkeypatch.setattr(manager, "_download_torrent", fake_download)

    await manager.run_download_cycle(force=True)

    assert downloaded == []


@pytest.mark.asyncio
async def test_download_cycle_rejects_low_leecher_candidate(monkeypatch):
    manager = _manager()
    manager.config.download.max_active_tasks = 2
    manager.config.download.rules.min_size_gb = 1
    manager.config.download.rules.min_leechers = 70
    manager.config.download.rules.max_seeders = 10
    manager.rule_engine = pilot_rules.RuleEngine(manager.config)
    monkeypatch.setattr(
        manager, "_get_download_capacity_budget_bytes", lambda _tasks: 1024**4
    )
    torrent = {
        "id": "medium-demand-low-seeder",
        "name": "Medium Demand Low Seeder",
        "size": 20 * 1024**3,
        "discount": "FREE",
        "discount_end_time": None,
        "remaining": {"hours": 24},
        "seeders": 8,
        "leechers": 55,
    }
    monkeypatch.setattr(
        pilot_core.state,
        "cached_data",
        {"torrents": [torrent], "error": None, "last_update": "fresh"},
    )
    monkeypatch.setattr(pilot_core, "check_disk_space", lambda _config: True)
    monkeypatch.setattr(
        pilot_core,
        "ensure_download_cache_fresh",
        lambda _config, **_kwargs: _async_value(True),
    )
    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(pilot_core, "qb_get_torrents", lambda _sid, **_kwargs: _async_value([]))
    downloaded = []

    async def fake_download(torrent_arg, sid, score):
        downloaded.append((torrent_arg["id"], sid, score))
        return True

    monkeypatch.setattr(manager, "_download_torrent", fake_download)

    await manager.run_download_cycle(force=True)

    assert downloaded == []


@pytest.mark.asyncio
async def test_download_cycle_rejects_saturated_high_seeder_candidate(monkeypatch):
    manager = _manager()
    manager.config.download.max_active_tasks = 2
    manager.config.download.rules.min_size_gb = 1
    manager.config.download.rules.min_leechers = 70
    manager.config.download.rules.max_seeders = 10
    manager.rule_engine = pilot_rules.RuleEngine(manager.config)
    monkeypatch.setattr(
        manager, "_get_download_capacity_budget_bytes", lambda _tasks: 1024**4
    )
    torrent = {
        "id": "saturated-popular",
        "name": "Saturated Popular",
        "size": 20 * 1024**3,
        "discount": "FREE",
        "discount_end_time": None,
        "remaining": {"hours": 24},
        "seeders": 80,
        "leechers": 90,
    }
    monkeypatch.setattr(
        pilot_core.state,
        "cached_data",
        {"torrents": [torrent], "error": None, "last_update": "fresh"},
    )
    monkeypatch.setattr(pilot_core, "check_disk_space", lambda _config: True)
    monkeypatch.setattr(
        pilot_core,
        "ensure_download_cache_fresh",
        lambda _config, **_kwargs: _async_value(True),
    )
    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(pilot_core, "qb_get_torrents", lambda _sid, **_kwargs: _async_value([]))
    downloaded = []

    async def fake_download(torrent_arg, sid, score):
        downloaded.append((torrent_arg["id"], sid, score))
        return True

    monkeypatch.setattr(manager, "_download_torrent", fake_download)

    await manager.run_download_cycle(force=True)

    assert downloaded == []



@pytest.mark.asyncio
async def test_download_cycle_does_not_add_torrent_beyond_disk_budget(monkeypatch):
    manager = _manager()
    manager.config.download.max_active_tasks = 2
    manager.config.download.rules.min_size_gb = 1
    manager.config.download.rules.min_leechers = 1
    manager.config.download.rules.max_seeders = 10
    manager.rule_engine = pilot_rules.RuleEngine(manager.config)
    torrent = {
        "id": "too-large",
        "name": "Too Large",
        "size": 20 * 1024**3,
        "discount": "FREE",
        "discount_end_time": None,
        "remaining": {"hours": 24},
        "seeders": 1,
        "leechers": 20,
    }
    monkeypatch.setattr(
        pilot_core.state,
        "cached_data",
        {"torrents": [torrent], "error": None, "last_update": "fresh"},
    )
    monkeypatch.setattr(pilot_core, "check_disk_space", lambda _config: True)
    monkeypatch.setattr(
        pilot_core,
        "ensure_download_cache_fresh",
        lambda _config, **_kwargs: _async_value(True),
    )
    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(pilot_core, "qb_get_torrents", lambda _sid, **_kwargs: _async_value([]))
    monkeypatch.setattr(manager, "_get_download_capacity_budget_bytes", lambda _tasks: 10 * 1024**3)
    downloaded = []

    async def fake_download(torrent_arg, sid, score):
        downloaded.append((torrent_arg["id"], sid, score))
        return True

    monkeypatch.setattr(manager, "_download_torrent", fake_download)

    await manager.run_download_cycle(force=True)

    assert downloaded == []


@pytest.mark.asyncio
async def test_missing_pilot_download_path_fails_closed_without_adding(monkeypatch):
    manager = _manager()
    downloaded = []

    def fake_exists(path):
        if path == "/downloads/mt_free_farm":
            return False
        return True

    async def fail_if_called():
        raise AssertionError("qB login must not run when disk path is missing")

    async def fake_download(*args):
        downloaded.append(args)
        return True


    monkeypatch.setattr(pilot_disk.os.path, "exists", fake_exists)
    monkeypatch.setattr(manager, "_download_torrent", fake_download)
    monkeypatch.setattr(pilot_core, "qb_login", fail_if_called)

    assert pilot_disk.check_disk_space(manager.config) is False

    await manager.run_download_cycle(force=True)
    assert downloaded == []


@pytest.mark.asyncio
async def test_dry_run_reports_missing_download_budget_path(monkeypatch):
    original_config = pilot_routes.pilot_manager.config
    original_rule_engine = pilot_routes.pilot_manager.rule_engine
    config = AutomationConfig()
    config.download.rules.min_size_gb = 1
    config.download.rules.max_seeders = 0
    config.download.rules.min_leechers = 0
    pilot_routes.pilot_manager.config = config
    pilot_routes.pilot_manager.rule_engine = pilot_rules.RuleEngine(config)
    torrent = {
        "id": "candidate",
        "name": "Candidate",
        "size": 20 * 1024**3,
        "discount": "FREE",
        "discount_end_time": None,
        "remaining": {"hours": 24},
        "seeders": 1,
        "leechers": 20,
    }

    def raise_missing_path(_tasks):
        raise pilot_disk.DownloadDiskError(
            "Download save path does not exist: /downloads/mt_free_farm"
        )

    try:
        monkeypatch.setattr(
            pilot_routes.state,
            "cached_data",
            {"torrents": [torrent], "error": None, "last_update": "fresh"},
        )
        monkeypatch.setattr(pilot_routes, "qb_login", lambda: _async_value("sid"))
        monkeypatch.setattr(
            pilot_routes,
            "qb_get_existing_mteam_ids",
            lambda _sid: _async_value(set()),
        )
        monkeypatch.setattr(pilot_routes, "qb_get_torrents", lambda _sid: _async_value([]))
        monkeypatch.setattr(
            pilot_routes.pilot_manager,
            "get_download_projection",
            raise_missing_path,
        )

        result = await pilot_routes.dry_run()

        assert result["download_candidates"] == []
        assert result["total_download_candidates"] == 0
        assert result["download_budget_bytes"] == 0
        assert result["current_disk_usage_percent"] is None
        assert result["projected_disk_usage_percent"] is None
        assert result["download_budget_error"] == (
            "Download save path does not exist: /downloads/mt_free_farm"
        )
    finally:
        pilot_routes.pilot_manager.config = original_config
        pilot_routes.pilot_manager.rule_engine = original_rule_engine



@pytest.mark.asyncio
async def test_dry_run_reports_projected_download_usage(monkeypatch):
    monkeypatch.setattr(
        pilot_routes.state,
        "cached_data",
        {"torrents": [], "error": None, "last_update": "fresh"},
    )
    monkeypatch.setattr(pilot_routes, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(
        pilot_routes,
        "qb_get_existing_mteam_ids",
        lambda _sid: _async_value(set()),
    )
    task = _task(
        "non-pilot-active",
        tags="RADAR",
        progress=0.25,
        ratio=0,
    )
    task["size"] = 400
    task["downloaded"] = 100

    class Usage:
        total = 1000
        used = 100

    monkeypatch.setattr(
        pilot_routes,
        "qb_get_torrents",
        lambda _sid: _async_value([task]),
    )
    monkeypatch.setattr(
        pilot_routes.pilot_manager.config.download,
        "disk_usage_threshold",
        90,
    )
    monkeypatch.setattr(
        pilot_core,
        "get_download_disk_usage",
        lambda _config: ("/downloads/mt_free_farm", Usage()),
    )
    monkeypatch.setattr(
        pilot_core,
        "_task_is_on_downloads_filesystem",
        lambda _task, _path: True,
    )

    result = await pilot_routes.dry_run()

    assert result["download_budget_bytes"] == 500
    assert result["current_disk_usage_percent"] == 10
    assert result["disk_usage_percent"] == 10
    assert result["projected_disk_usage_percent"] == 40
    assert result["active_download_remaining_bytes"] == 300
    assert result["disk_usage_threshold_percent"] == 90
    assert result["download_budget_error"] is None


def test_non_pilot_incomplete_download_reduces_download_budget(monkeypatch):
    manager = _manager()
    manager.config.download.disk_usage_threshold = 90
    task = _task(
        "non-pilot-active",
        tags="RADAR",
        progress=0.25,
        ratio=0,
    )
    task["size"] = 400
    task["downloaded"] = 100

    class Usage:
        total = 1000
        used = 100

    monkeypatch.setattr(
        pilot_core,
        "get_download_disk_usage",
        lambda _config: ("/downloads/mt_free_farm", Usage()),
    )
    monkeypatch.setattr(
        pilot_core,
        "_task_is_on_downloads_filesystem",
        lambda _task, _path: True,
    )

    projection = manager.get_download_projection([task])

    assert projection["current_disk_usage_percent"] == 10
    assert projection["disk_usage_percent"] == 10
    assert projection["projected_disk_usage_percent"] == 40
    assert projection["active_download_remaining_bytes"] == 300
    assert projection["download_budget_bytes"] == 500
    assert projection["disk_usage_threshold_percent"] == 90
    assert manager._get_download_capacity_budget_bytes([task]) == 500


@pytest.mark.asyncio
async def test_stats_reports_current_and_projected_download_usage(monkeypatch):
    monkeypatch.setattr(pilot_routes, "qb_login", lambda: _async_value("sid"))
    task = _task(
        "non-pilot-active",
        tags="RADAR",
        progress=0.25,
        ratio=0,
    )
    task["size"] = 400
    task["downloaded"] = 100

    class Usage:
        total = 1000
        used = 100

    monkeypatch.setattr(
        pilot_routes,
        "qb_get_torrents",
        lambda _sid: _async_value([task]),
    )
    monkeypatch.setattr(
        pilot_routes.pilot_manager.config.download,
        "disk_usage_threshold",
        90,
    )
    monkeypatch.setattr(
        pilot_core,
        "get_download_disk_usage",
        lambda _config: ("/downloads/mt_free_farm", Usage()),
    )
    monkeypatch.setattr(
        pilot_core,
        "_task_is_on_downloads_filesystem",
        lambda _task, _path: True,
    )

    stats = await pilot_routes.get_stats()

    assert stats["disk_usage_percent"] == 10
    assert stats["current_disk_usage_percent"] == 10
    assert stats["projected_disk_usage_percent"] == 40
    assert stats["active_download_remaining_bytes"] == 300
    assert stats["download_budget_bytes"] == 500
    assert stats["disk_usage_threshold_percent"] == 90


@pytest.mark.asyncio
async def test_download_cycle_does_not_pause_existing_tasks_when_projected_over_budget(monkeypatch):
    manager = _manager()
    manager.config.download.max_active_tasks = 2
    torrent = {
        "id": "candidate",
        "name": "Candidate",
        "size": 20 * 1024**3,
        "discount": "FREE",
        "discount_end_time": None,
        "remaining": {"hours": 24},
        "seeders": 1,
        "leechers": 100,
    }
    monkeypatch.setattr(
        pilot_core.state,
        "cached_data",
        {"torrents": [torrent], "error": None, "last_update": "fresh"},
    )
    monkeypatch.setattr(pilot_core, "check_disk_space", lambda _config: True)
    monkeypatch.setattr(
        pilot_core,
        "ensure_download_cache_fresh",
        lambda _config, **_kwargs: _async_value(True),
    )
    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(pilot_core, "qb_get_existing_mteam_ids", lambda _sid, **_kwargs: _async_value(set()))
    tasks = [
        _task("big", progress=0.2),
        _task("small", progress=0.9),
    ]
    monkeypatch.setattr(pilot_core, "qb_get_torrents", lambda _sid, **_kwargs: _async_value(tasks))
    monkeypatch.setattr(manager, "_get_download_capacity_budget_bytes", lambda _tasks: -1)
    downloaded = []

    async def fake_download(torrent_arg, sid, score):
        downloaded.append((torrent_arg["id"], sid, score))
        return True

    monkeypatch.setattr(manager, "_download_torrent", fake_download)

    await manager.run_download_cycle(force=True)

    assert downloaded == []

def test_score_prioritizes_leechers_over_seeders_gap():
    config = AutomationConfig()
    rules = config.download.rules
    rules.min_size_gb = 1
    low_supply = {
        "size": 20 * 1024**3,
        "discount": "FREE",
        "discount_end_time": None,
        "seeders": 5,
        "leechers": 80,
    }
    saturated = {
        **low_supply,
        "seeders": 80,
        "leechers": 80,
    }

    assert pilot_rules.calculate_score(low_supply, rules) > pilot_rules.calculate_score(
        saturated,
        rules,
    )


def test_score_prioritizes_high_demand_over_long_free_runway():
    config = AutomationConfig()
    rules = config.download.rules
    rules.min_size_gb = 1
    low_demand_long_free = {
        "size": 20 * 1024**3,
        "discount": "FREE",
        "remaining": {"hours": 168},
        "seeders": 5,
        "leechers": 40,
    }
    high_demand_short_free = {
        **low_demand_long_free,
        "remaining": {"hours": 24},
        "seeders": 5,
        "leechers": 200,
    }

    assert pilot_rules.calculate_score(high_demand_short_free, rules) > pilot_rules.calculate_score(
        low_demand_long_free,
        rules,
    )



def test_score_gives_bounded_bonus_to_2x_free_over_equivalent_free():
    config = AutomationConfig()
    rules = config.download.rules
    rules.min_size_gb = 1
    free = {
        "size": 20 * 1024**3,
        "discount": "FREE",
        "remaining": {"hours": 24},
        "seeders": 5,
        "leechers": 100,
    }
    two_x_free = {**free, "discount": "_2X_FREE"}

    free_score = pilot_rules.calculate_score(free, rules)
    two_x_free_score = pilot_rules.calculate_score(two_x_free, rules)

    assert "_2X_FREE" in rules.discount_types
    assert two_x_free_score > free_score
    assert two_x_free_score - free_score == pytest.approx(pilot_rules.TWO_X_FREE_SCORE_BONUS)


@pytest.mark.asyncio
async def test_elimination_ratio_uses_only_speed_scored_eligible_tasks(monkeypatch):
    eligible_low = _task("eligible-low", speed=500.0, score=0.1)
    eligible_high = _task("eligible-high", speed=500.0, score=0.9)
    protected = [
        _task(
            f"protected-{index}",
            progress=0.5,
            seeding_time=0,
            added_on=time.time(),
        )
        for index in range(8)
    ]
    deleted = []

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    manager = _manager()
    manager.config.cleanup.min_seed_time_hours = 1
    manager.config.cleanup.max_download_time_hours = 12
    manager.config.cleanup.min_current_users = 0
    manager.config.cleanup.min_share_ratio = 0
    manager.config.cleanup.min_upload_speed_kbps = 200
    manager.config.cleanup.elimination_ratio = 50
    manager.rule_engine = pilot_rules.RuleEngine(manager.config)

    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(
        pilot_core,
        "qb_get_torrents",
        lambda _sid, **_kwargs: _async_value([eligible_low, eligible_high, *protected]),
    )
    monkeypatch.setattr(pilot_core, "qb_delete_torrent", fake_delete)

    await manager.run_cleanup_cycle(force=True)

    assert deleted == [("eligible-low", "sid", True)]


@pytest.mark.asyncio
async def test_disk_pressure_cleanup_uses_pressure_ratio_when_download_budget_below_min_size(monkeypatch):
    low_score = _task("low-score", speed=500.0, score=0.1)
    high_score = _task("high-score", speed=500.0, score=0.9)
    deleted = []

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    manager = _manager()
    manager.config.download.rules.min_size_gb = 10
    manager.config.cleanup.min_seed_time_hours = 1
    manager.config.cleanup.min_share_ratio = 0
    manager.config.cleanup.min_current_users = 0
    manager.config.cleanup.min_upload_speed_kbps = 200
    manager.config.cleanup.elimination_ratio = 0
    manager.config.cleanup.disk_pressure_elimination_ratio = 50
    manager.rule_engine = pilot_rules.RuleEngine(manager.config)

    monkeypatch.setattr(
        manager,
        "get_download_projection",
        lambda _tasks: {
            "download_budget_bytes": 9 * 1024**3,
            "projected_disk_usage_percent": 89,
        },
    )
    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(
        pilot_core,
        "qb_get_torrents",
        lambda _sid, **_kwargs: _async_value([low_score, high_score]),
    )
    monkeypatch.setattr(pilot_core, "qb_delete_torrent", fake_delete)

    await manager.run_cleanup_cycle(force=True)

    assert deleted == [("low-score", "sid", True)]


@pytest.mark.asyncio
async def test_disk_pressure_cleanup_is_disabled_when_pressure_ratio_is_zero(monkeypatch):
    low_score = _task("low-score", speed=500.0, score=0.1)
    high_score = _task("high-score", speed=500.0, score=0.9)
    deleted = []

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    manager = _manager()
    manager.config.download.rules.min_size_gb = 10
    manager.config.cleanup.min_seed_time_hours = 1
    manager.config.cleanup.min_share_ratio = 0
    manager.config.cleanup.min_current_users = 0
    manager.config.cleanup.min_upload_speed_kbps = 200
    manager.config.cleanup.elimination_ratio = 0
    manager.config.cleanup.disk_pressure_elimination_ratio = 0
    manager.rule_engine = pilot_rules.RuleEngine(manager.config)

    monkeypatch.setattr(
        manager,
        "get_download_projection",
        lambda _tasks: {
            "download_budget_bytes": 9 * 1024**3,
            "projected_disk_usage_percent": 89,
        },
    )
    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(
        pilot_core,
        "qb_get_torrents",
        lambda _sid, **_kwargs: _async_value([low_score, high_score]),
    )
    monkeypatch.setattr(pilot_core, "qb_delete_torrent", fake_delete)

    await manager.run_cleanup_cycle(force=True)

    assert deleted == []


@pytest.mark.asyncio
async def test_dry_run_previews_disk_pressure_cleanup_after_maturity_and_history_gates(monkeypatch):
    original_config = pilot_routes.pilot_manager.config
    original_rule_engine = pilot_routes.pilot_manager.rule_engine

    config = AutomationConfig()
    config.download.rules.min_size_gb = 10
    config.cleanup.min_seed_time_hours = 1
    config.cleanup.min_share_ratio = 0
    config.cleanup.min_current_users = 0
    config.cleanup.min_upload_speed_kbps = 200
    config.cleanup.elimination_ratio = 0
    config.cleanup.disk_pressure_elimination_ratio = 50

    eligible_low = _task("eligible-low", speed=500.0, score=0.1)
    eligible_high = _task("eligible-high", speed=500.0, score=0.9)
    hnr_protected = _task(
        "hnr-protected",
        speed=500.0,
        score=0.0,
        seeding_time=0,
    )
    no_history = _task("no-history", speed=-1.0, score=0.0)
    tasks = [eligible_low, eligible_high, hnr_protected, no_history]

    def fake_get_speed(task, window_minutes=30, *, record=True):
        assert record is False
        return float(task["speed"])

    try:
        pilot_routes.pilot_manager.config = config
        pilot_routes.pilot_manager.rule_engine = pilot_rules.RuleEngine(config)
        monkeypatch.setattr(
            pilot_routes.pilot_manager.cleanup_tracker,
            "cleanup_upload_history",
            lambda active_hashes: None,
        )
        monkeypatch.setattr(
            pilot_routes.pilot_manager.cleanup_tracker,
            "get_sliding_window_speed",
            fake_get_speed,
        )
        monkeypatch.setattr(
            pilot_routes.pilot_manager.cleanup_tracker,
            "calculate_cleanup_score",
            lambda task, avg_speed_kbps: task["score"],
        )

        monkeypatch.setattr(
            pilot_routes.state,
            "cached_data",
            {"torrents": [], "error": None, "last_update": "fresh"},
        )
        monkeypatch.setattr(pilot_routes, "qb_login", lambda: _async_value("sid"))
        monkeypatch.setattr(
            pilot_routes,
            "qb_get_existing_mteam_ids",
            lambda _sid: _async_value(set()),
        )
        monkeypatch.setattr(
            pilot_routes,
            "qb_get_torrents",
            lambda _sid: _async_value(tasks),
        )
        monkeypatch.setattr(
            pilot_routes.pilot_manager,
            "get_download_projection",
            lambda _tasks: {
                "disk_usage_percent": 89,
                "current_disk_usage_percent": 89,
                "projected_disk_usage_percent": 89,
                "active_download_remaining_bytes": 0,
                "download_budget_bytes": 9 * 1024**3,
                "disk_usage_threshold_percent": 90,
            },
        )

        result = await pilot_routes.dry_run()

        assert len(result["cleanup_candidates"]) == 1
        candidate = result["cleanup_candidates"][0]
        assert candidate["name"] == "eligible-low"
        assert candidate["hash"] == "eligible-low"
        assert candidate["ratio"] == 2.0
        assert candidate["avg_speed_kbps"] == 500.0
        assert candidate["phase"] == "disk_pressure"
        assert "disk pressure" in candidate["reason"].lower()
    finally:
        pilot_routes.pilot_manager.config = original_config
        pilot_routes.pilot_manager.rule_engine = original_rule_engine


async def _async_value(value):
    return value
