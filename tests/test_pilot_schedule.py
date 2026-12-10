import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import ValidationError

from app.config import BEIJING_TZ
from app.core import pilot, pilot_schedule
from app.models import AutomationConfig, PilotScheduleConfig
from app.services import qbittorrent


@pytest.mark.parametrize(
    "start,end,hour,expected",
    [(18, 2, 17, False), (18, 2, 18, True), (18, 2, 0, True),
     (18, 2, 2, False), (1, 6, 1, True), (1, 6, 6, False), (2, 2, 2, False)],
)
def test_quiet_hours_use_beijing_time(start, end, hour, expected):
    config = PilotScheduleConfig(quiet_hours_enabled=True, quiet_start_hour=start, quiet_end_hour=end)
    beijing = datetime(2026, 12, 8, hour, tzinfo=BEIJING_TZ)
    assert pilot_schedule.in_quiet_hours(config, beijing.astimezone(timezone.utc)) is expected


@pytest.mark.parametrize("invalid", [{"min_upload_mib": 6}, {"jitter_min_minutes": 16}])
def test_schedule_rejects_inverted_ranges(invalid):
    with pytest.raises(ValidationError):
        AutomationConfig(schedule=invalid)


@pytest.mark.asyncio
async def test_quiet_hours_block_automatic_and_forced_downloads(monkeypatch):
    monkeypatch.setattr(pilot, "load_pilot_config", AutomationConfig)
    manager = pilot.PilotManager()
    manager.config.schedule.quiet_hours_enabled = True
    monkeypatch.setattr(pilot, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 12, 8, 19, tzinfo=tz)))
    check_disk = Mock()
    monkeypatch.setattr(pilot, "check_disk_space", check_disk)

    await manager.run_download_cycle()
    await manager.run_download_cycle(force=True)

    check_disk.assert_not_called()


@pytest.mark.asyncio
async def test_schedule_isolates_pause_and_resume(monkeypatch, tmp_path):
    hour = 18
    monkeypatch.setattr(pilot_schedule, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 12, 8, hour, tzinfo=tz)))
    clock = pilot_schedule.PilotSchedule(state_path=tmp_path / "schedule_state.json")
    config = PilotScheduleConfig(quiet_hours_enabled=True)
    tasks = [
        {"hash": f"{i:040x}", "tags": tags, "state": state}
        for i, (tags, state) in enumerate([
            ("PILOT, MTID:42", "downloading"),
            ("PILOT", "uploading"),
            ("PILOT", "pausedDL"),
            ("PILOT", "error"),
            ("PILOTING", "uploading"),
            ("声呐做种", "uploading"),
            ("PILOT, RaDaR", "downloading"),
            ("PILOT, 雷达下载", "downloading"),
            ("PILOT, 保种魔力", "downloading"),
            ("PILOT, 考核下载", "downloading"),
            ("PILOT, RADAR", "pausedUP"),
            ("PILOT, 雷达下载", "pausedUP"),
            ("PILOT, 保种魔力", "pausedUP"),
            ("PILOT, 考核下载", "stoppedDL"),
            ("", "pausedDL"),
        ])
    ]
    monkeypatch.setattr(pilot_schedule, "qb_login", AsyncMock(return_value="sid"))
    monkeypatch.setattr(pilot_schedule, "qb_get_torrents", AsyncMock(return_value=tasks))

    async def pause(sid, hashes, *, eligible):
        assert sid == "sid"
        assert hashes == [task["hash"] for task in tasks[:2]]
        assert [task for task in tasks if eligible(task)] == tasks[:2]
        tasks[0]["state"] = "stoppedDL"
        tasks[1]["state"] = "stoppedUP"
        return {"success": True, "failed": []}

    async def resume(sid, hashes, *, eligible):
        assert sid == "sid"
        # Only tasks[0] and tasks[1] were paused by the scheduler; pre-paused tasks[2] is untouched.
        assert hashes == [task["hash"] for task in tasks[:2]]
        assert [task for task in tasks if eligible(task)] == tasks[:2]
        return {"success": True, "failed": []}

    pause_mock, resume_mock = AsyncMock(side_effect=pause), AsyncMock(side_effect=resume)
    monkeypatch.setattr(pilot_schedule, "qb_pause_torrents", pause_mock)
    monkeypatch.setattr(pilot_schedule, "qb_resume_torrents", resume_mock)
    upload = AsyncMock()
    monkeypatch.setattr(pilot_schedule, "qb_set_upload_limit", upload)

    await clock.tick(config)
    await clock.tick(config)
    pause_mock.assert_awaited_once()
    resume_mock.assert_not_awaited()

    hour = 2
    await clock.tick(config)
    await clock.tick(config)
    resume_mock.assert_awaited_once()
    upload.assert_not_awaited()


@pytest.mark.asyncio
async def test_schedule_persists_pauses_across_restart_and_disable(monkeypatch, tmp_path):
    state_file = tmp_path / "schedule_state.json"
    hour = 19
    monkeypatch.setattr(pilot_schedule, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 12, 8, hour, tzinfo=tz)))
    tasks = [
        {"hash": f"{0:040x}", "tags": "PILOT", "state": "downloading"},
        {"hash": f"{1:040x}", "tags": "PILOT", "state": "pausedDL"},
    ]
    monkeypatch.setattr(pilot_schedule, "qb_login", AsyncMock(return_value="sid"))
    monkeypatch.setattr(pilot_schedule, "qb_get_torrents", AsyncMock(return_value=tasks))

    async def pause(sid, hashes, *, eligible):
        tasks[0]["state"] = "pausedDL"
        return {"success": True, "failed": []}

    resume_mock = AsyncMock(return_value={"success": True, "failed": []})
    monkeypatch.setattr(pilot_schedule, "qb_pause_torrents", AsyncMock(side_effect=pause))
    monkeypatch.setattr(pilot_schedule, "qb_resume_torrents", resume_mock)

    first = pilot_schedule.PilotSchedule(state_path=state_file)
    await first.tick(PilotScheduleConfig(quiet_hours_enabled=True))
    assert state_file.exists()

    # Simulate restart while still in quiet hours, but user disabled quiet_hours_enabled.
    restarted = pilot_schedule.PilotSchedule(state_path=state_file)
    await restarted.tick(PilotScheduleConfig(quiet_hours_enabled=False))
    resume_mock.assert_awaited_once()
    assert resume_mock.call_args.args[1] == [tasks[0]["hash"]]


@pytest.mark.asyncio
async def test_schedule_discards_stale_upload_limit_when_disabled_mid_tick(monkeypatch, tmp_path):
    monkeypatch.setattr(pilot_schedule, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 12, 8, 10, tzinfo=tz)))
    live_config = PilotScheduleConfig(dynamic_upload_limit_enabled=True)

    async def login_and_disable():
        live_config.dynamic_upload_limit_enabled = False
        return "sid"

    upload = AsyncMock(return_value=True)
    monkeypatch.setattr(pilot_schedule, "qb_login", AsyncMock(side_effect=login_and_disable))
    monkeypatch.setattr(pilot_schedule, "qb_set_upload_limit", upload)

    clock = pilot_schedule.PilotSchedule(state_path=tmp_path / "schedule_state.json")
    await clock.tick(live_config.model_copy(), get_config=lambda: live_config)
    upload.assert_not_awaited()


@pytest.mark.asyncio
async def test_upload_limit_runs_only_when_enabled_and_due_outside_quiet_hours(monkeypatch):
    now, hour = 100, 18
    monkeypatch.setattr(pilot_schedule, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(pilot_schedule, "datetime", SimpleNamespace(now=lambda tz: datetime(2026, 12, 8, hour, tzinfo=tz)))
    monkeypatch.setattr(pilot_schedule, "qb_login", AsyncMock(return_value="sid"))
    monkeypatch.setattr(pilot_schedule, "qb_get_torrents", AsyncMock(return_value=[]))
    upload = AsyncMock(return_value=True)
    monkeypatch.setattr(pilot_schedule, "qb_set_upload_limit", upload)
    random = SimpleNamespace(uniform=Mock(return_value=3.5), randint=Mock(return_value=363))
    monkeypatch.setattr(pilot_schedule, "random", random)
    clock = pilot_schedule.PilotSchedule()
    config = PilotScheduleConfig(quiet_hours_enabled=True, dynamic_upload_limit_enabled=True)

    await clock.tick(config)
    upload.assert_not_awaited()

    hour = 2
    await clock.tick(config)
    upload.assert_awaited_once_with("sid", int(3.5 * 1024**2))
    random.uniform.assert_called_once_with(2.0, 5.0)
    random.randint.assert_called_once_with(300, 900)

    now = 462
    assert await clock.tick(config) == 1
    upload.assert_awaited_once()
    now = 463
    await clock.tick(config)
    assert upload.await_count == 2

    config.dynamic_upload_limit_enabled = False
    now = 900
    await clock.tick(config)
    assert upload.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_failure", [401, 403])
async def test_upload_limit_reauthenticates_and_sends_qb_preferences(monkeypatch, auth_failure):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(auth_failure if len(requests) == 1 else 200)

    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_class(
        transport=httpx.MockTransport(handle), **kwargs
    ))
    monkeypatch.setattr(qbittorrent, "QBITTORRENT_URL", "http://qb.local")
    monkeypatch.setattr(qbittorrent, "qb_session_cookies", lambda sid: {"SID": sid})
    monkeypatch.setattr(qbittorrent, "qb_clear_session", Mock())
    login = AsyncMock(return_value="fresh")
    monkeypatch.setattr(qbittorrent, "qb_login", login)

    assert await qbittorrent.qb_set_upload_limit("expired", 2 * 1024**2)
    login.assert_awaited_once_with(force_new=True)
    assert [request.headers["Cookie"] for request in requests] == ["SID=expired", "SID=fresh"]
    for request in requests:
        assert request.url.path == "/api/v2/app/setPreferences"
        assert json.loads(parse_qs(request.content.decode())["json"][0]) == {"up_limit": 2 * 1024**2}


@pytest.mark.asyncio
async def test_quiet_hours_skip_automatic_cleanup_and_reset_upload_history(monkeypatch, tmp_path):
    monkeypatch.setattr(pilot, "load_pilot_config", AutomationConfig)
    manager = pilot.PilotManager()
    manager.schedule = pilot_schedule.PilotSchedule(state_path=tmp_path / "schedule_state.json")
    manager.config.cleanup.enabled = True
    manager.config.schedule.quiet_hours_enabled = True
    manager.cleanup_tracker.upload_history["a" * 40] = [(1000.0, 1024)]
    monkeypatch.setattr(
        pilot,
        "datetime",
        SimpleNamespace(now=lambda tz: datetime(2026, 12, 8, 19, tzinfo=tz)),
    )
    login = AsyncMock(return_value="sid")
    monkeypatch.setattr(pilot, "qb_login", login)

    await manager.run_cleanup_cycle()

    login.assert_not_awaited()
    assert manager.cleanup_tracker.upload_history == {}


@pytest.mark.asyncio
async def test_pending_resume_only_skips_pending_hashes_not_active_torrents(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(pilot, "load_pilot_config", AutomationConfig)
    manager = pilot.PilotManager()
    manager.schedule = pilot_schedule.PilotSchedule(state_path=tmp_path / "schedule_state.json")
    pending_hash = "a" * 40
    active_hash = "c" * 40
    manager.schedule._paused_hashes.add(pending_hash)
    manager.config.cleanup.enabled = True
    manager.config.schedule.quiet_hours_enabled = True
    manager.config.download.save_path = "/downloads/mt_free_farm"
    manager.cleanup_tracker.upload_history[pending_hash] = [(1000.0, 1024)]
    monkeypatch.setattr(
        pilot,
        "datetime",
        SimpleNamespace(now=lambda tz: datetime(2026, 12, 8, 12, tzinfo=tz)),
    )
    pending_task = {
        "hash": pending_hash,
        "name": "Pending Resume Seed",
        "tags": "PILOT,MTID:111",
        "save_path": "/downloads/mt_free_farm",
        "state": "error",
        "progress": 1.0,
        "seeding_time": 48 * 3600,
        "ratio": 1.5,
    }
    active_broken_task = {
        "hash": active_hash,
        "name": "Unrelated Broken Seed",
        "tags": "PILOT,MTID:222",
        "save_path": "/downloads/mt_free_farm",
        "state": "error",
        "progress": 1.0,
        "seeding_time": 48 * 3600,
        "ratio": 1.5,
    }
    monkeypatch.setattr(pilot, "qb_login", AsyncMock(return_value="sid"))
    monkeypatch.setattr(pilot, "qb_get_torrents", AsyncMock(return_value=[pending_task, active_broken_task]))
    delete_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_delete_task", delete_mock)

    await manager.run_cleanup_cycle()

    assert pending_hash in manager.schedule.pending_resume_hashes()
    assert pending_hash not in manager.cleanup_tracker.upload_history
    delete_mock.assert_awaited_once()
    assert delete_mock.await_args.args[0]["hash"] == active_hash


@pytest.mark.asyncio
async def test_phase1_and_phase2_protect_paused_torrents_and_respect_time_active(
    monkeypatch, tmp_path
):
    import time as time_module

    monkeypatch.setattr(pilot, "load_pilot_config", AutomationConfig)
    manager = pilot.PilotManager()
    manager.schedule = pilot_schedule.PilotSchedule(state_path=tmp_path / "schedule_state.json")
    manager.config.cleanup.enabled = True
    manager.config.cleanup.min_seed_time_hours = 24
    manager.config.cleanup.min_upload_speed_kbps = 200
    manager.config.cleanup.max_download_time_hours = 12
    manager.config.download.save_path = "/downloads/mt_free_farm"
    monkeypatch.setattr(
        pilot,
        "datetime",
        SimpleNamespace(now=lambda tz: datetime(2026, 12, 8, 12, tzinfo=tz)),
    )
    now = time_module.time()
    paused_dl_hash = "b" * 40
    paused_up_hash = "d" * 40
    resumed_dl_hash = "e" * 40
    manager.cleanup_tracker.upload_history[paused_up_hash] = [(now - 2000, 1000)]

    tasks = [
        {
            "hash": paused_dl_hash,
            "name": "Paused Incomplete Download",
            "tags": "PILOT,MTID:12345",
            "save_path": "/downloads/mt_free_farm",
            "state": "pausedDL",
            "progress": 0.4,
            "added_on": now - 20 * 3600,
            "dlspeed": 0,
            "ratio": 0.0,
            "num_complete": 0,
            "num_incomplete": 0,
        },
        {
            "hash": paused_up_hash,
            "name": "Paused Mature Seed",
            "tags": "PILOT,MTID:12346",
            "save_path": "/downloads/mt_free_farm",
            "state": "pausedUP",
            "progress": 1.0,
            "seeding_time": 48 * 3600,
            "ratio": 1.5,
            "uploaded": 1000,
            "upspeed": 0,
            "num_complete": 1,
            "num_incomplete": 0,
        },
        {
            "hash": resumed_dl_hash,
            "name": "Just Resumed Overnight Download",
            "tags": "PILOT,MTID:12347",
            "save_path": "/downloads/mt_free_farm",
            "state": "stalledDL",
            "progress": 0.5,
            "added_on": now - 18 * 3600,
            "time_active": 2 * 3600,
            "dlspeed": 0,
            "ratio": 0.1,
            "num_complete": 5,
            "num_incomplete": 20,
        },
    ]
    monkeypatch.setattr(pilot, "qb_login", AsyncMock(return_value="sid"))
    monkeypatch.setattr(pilot, "qb_get_torrents", AsyncMock(return_value=tasks))
    delete_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_delete_task", delete_mock)

    await manager.run_cleanup_cycle()

    delete_mock.assert_not_awaited()
    # Paused mature seed should be dropped from active upload_history so resume starts fresh
    assert paused_up_hash not in manager.cleanup_tracker.upload_history


@pytest.mark.asyncio
async def test_delete_task_rechecks_quiet_hours_before_qb_delete(monkeypatch, tmp_path):
    monkeypatch.setattr(pilot, "load_pilot_config", AutomationConfig)
    manager = pilot.PilotManager()
    manager.schedule = pilot_schedule.PilotSchedule(state_path=tmp_path / "schedule_state.json")
    manager.config.schedule.quiet_hours_enabled = True
    manager.config.download.save_path = "/downloads/mt_free_farm"
    monkeypatch.setattr(
        pilot,
        "datetime",
        SimpleNamespace(now=lambda tz: datetime(2026, 12, 8, 18, tzinfo=tz)),
    )
    qb_delete = AsyncMock(return_value=True)
    monkeypatch.setattr(pilot, "qb_delete_torrent", qb_delete)
    task = {
        "hash": "f" * 40,
        "name": "Boundary Race Seed",
        "tags": "PILOT,MTID:999",
        "save_path": "/downloads/mt_free_farm",
    }

    deleted_auto = await manager._delete_task(task, "sid", "Low speed", force=False)
    assert deleted_auto is False
    qb_delete.assert_not_awaited()

    deleted_forced = await manager._delete_task(task, "sid", "Manual cleanup", force=True)
    assert deleted_forced is True
    qb_delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_dry_run_skips_paused_torrents_with_preloaded_history(monkeypatch, tmp_path):
    import time as time_module
    from app.routes import pilot as pilot_routes

    now = time_module.time()
    paused_hash = "9" * 40
    orig_config = pilot_routes.pilot_manager.config
    orig_schedule = pilot_routes.pilot_manager.schedule
    orig_history = dict(pilot_routes.pilot_manager.cleanup_tracker.upload_history)
    try:
        cfg = AutomationConfig()
        cfg.cleanup.enabled = True
        cfg.cleanup.min_seed_time_hours = 24
        cfg.cleanup.min_upload_speed_kbps = 200
        cfg.download.save_path = "/downloads/mt_free_farm"
        pilot_routes.pilot_manager.config = cfg
        pilot_routes.pilot_manager.schedule = pilot_schedule.PilotSchedule(
            state_path=tmp_path / "schedule_state.json"
        )
        pilot_routes.pilot_manager.cleanup_tracker.upload_history[paused_hash] = [(now - 2000, 1000)]

        paused_seed = {
            "hash": paused_hash,
            "name": "Paused Mature Seed",
            "tags": "PILOT,MTID:555",
            "save_path": "/downloads/mt_free_farm",
            "state": "pausedUP",
            "progress": 1.0,
            "seeding_time": 48 * 3600,
            "ratio": 1.5,
            "uploaded": 1000,
            "upspeed": 0,
            "num_complete": 10,
            "num_incomplete": 5,
        }
        monkeypatch.setattr(pilot_routes, "qb_login", AsyncMock(return_value="sid"))
        monkeypatch.setattr(pilot_routes, "qb_get_existing_mteam_ids", AsyncMock(return_value=set()))
        monkeypatch.setattr(pilot_routes, "qb_get_torrents", AsyncMock(return_value=[paused_seed]))
        monkeypatch.setattr(pilot_routes.state, "cached_data", {"torrents": []})

        result = await pilot_routes.dry_run()
        assert result["cleanup_candidates"] == []
    finally:
        pilot_routes.pilot_manager.config = orig_config
        pilot_routes.pilot_manager.schedule = orig_schedule
        pilot_routes.pilot_manager.cleanup_tracker.upload_history = orig_history


@pytest.mark.asyncio
async def test_upload_boost_persists_overrides_ticks_and_reverts_on_quiet_hours(monkeypatch, tmp_path):
    now_dt = datetime(2026, 12, 10, 12, 0, tzinfo=BEIJING_TZ)
    mono = 100.0
    monkeypatch.setattr(pilot_schedule, "datetime", SimpleNamespace(
        now=lambda tz=None: now_dt,
        fromtimestamp=datetime.fromtimestamp,
    ))
    monkeypatch.setattr(pilot_schedule, "time", SimpleNamespace(monotonic=lambda: mono))
    monkeypatch.setattr(pilot_schedule, "qb_login", AsyncMock(return_value="sid"))
    monkeypatch.setattr(pilot_schedule, "qb_get_torrents", AsyncMock(return_value=[]))
    upload = AsyncMock(return_value=True)
    monkeypatch.setattr(pilot_schedule, "qb_set_upload_limit", upload)
    rand = SimpleNamespace(uniform=Mock(side_effect=[8.0, 3.5]), randint=Mock(return_value=300))
    monkeypatch.setattr(pilot_schedule, "random", rand)

    state_path = tmp_path / "schedule_state.json"
    config = PilotScheduleConfig(
        quiet_hours_enabled=True,
        quiet_start_hour=18,
        quiet_end_hour=10,
        dynamic_upload_limit_enabled=True,
        min_upload_mib=2.0,
        max_upload_mib=5.0,
    )
    clock = pilot_schedule.PilotSchedule(state_path=state_path)
    status = clock.activate_boost(config, min_upload_mib=6.0, max_upload_mib=10.0)
    assert status["active"] is True
    assert status["min_upload_mib"] == 6.0
    assert status["max_upload_mib"] == 10.0
    assert status["expires_at"].startswith("2026-12-10T18:00:00")

    # Persists across restart
    restarted = pilot_schedule.PilotSchedule(state_path=state_path)
    assert restarted.get_boost_status(config)["active"] is True

    # Uses boost range during active window
    await restarted.tick(config)
    rand.uniform.assert_called_once_with(6.0, 10.0)
    upload.assert_awaited_once_with("sid", int(8.0 * 1024**2))

    # Entering quiet hours clears boost automatically
    now_dt = datetime(2026, 12, 10, 18, 0, tzinfo=BEIJING_TZ)
    await restarted.tick(config)
    assert restarted.get_boost_status(config)["active"] is False

    # Next day at 10:00 uses default 2.0-5.0 range again
    now_dt = datetime(2026, 12, 11, 10, 0, tzinfo=BEIJING_TZ)
    mono = 500.0
    await restarted.tick(config)
    assert rand.uniform.call_args_list[-1].args == (2.0, 5.0)
    assert upload.await_args_list[-1].args == ("sid", int(3.5 * 1024**2))


@pytest.mark.asyncio
async def test_upload_boost_rejects_quiet_hours_and_supports_manual_cancel(monkeypatch, tmp_path):
    from fastapi import HTTPException
    from app.models import PilotBoostRequest
    from app.routes import pilot as pilot_routes

    now_dt = datetime(2026, 12, 10, 19, 0, tzinfo=BEIJING_TZ)
    monkeypatch.setattr(pilot_schedule, "datetime", SimpleNamespace(
        now=lambda tz=None: now_dt,
        fromtimestamp=datetime.fromtimestamp,
    ))
    monkeypatch.setattr(pilot_schedule, "qb_login", AsyncMock(return_value="sid"))
    upload = AsyncMock(return_value=True)
    monkeypatch.setattr(pilot_schedule, "qb_set_upload_limit", upload)

    orig_config = pilot_routes.pilot_manager.config
    orig_schedule = pilot_routes.pilot_manager.schedule
    try:
        cfg = AutomationConfig()
        cfg.schedule.quiet_hours_enabled = True
        cfg.schedule.quiet_start_hour = 18
        cfg.schedule.quiet_end_hour = 10
        cfg.schedule.dynamic_upload_limit_enabled = True
        pilot_routes.pilot_manager.config = cfg
        pilot_routes.pilot_manager.schedule = pilot_schedule.PilotSchedule(
            state_path=tmp_path / "schedule_state.json"
        )

        # Rejected during quiet hours
        with pytest.raises(HTTPException) as exc_info:
            await pilot_routes.activate_upload_boost(PilotBoostRequest())
        assert exc_info.value.status_code == 400

        # Succeeds outside quiet hours and applies immediately
        now_dt = datetime(2026, 12, 10, 12, 0, tzinfo=BEIJING_TZ)
        activated = await pilot_routes.activate_upload_boost(
            PilotBoostRequest(min_upload_mib=6.0, max_upload_mib=10.0, duration_minutes=120)
        )
        assert activated["active"] is True
        assert activated["remaining_seconds"] == 7200
        assert upload.await_count == 1

        # Manual cancel reverts immediately
        cancelled = await pilot_routes.cancel_upload_boost()
        assert cancelled["active"] is False
        assert upload.await_count == 2
    finally:
        pilot_routes.pilot_manager.config = orig_config
        pilot_routes.pilot_manager.schedule = orig_schedule

