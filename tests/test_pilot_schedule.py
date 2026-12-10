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
async def test_pending_schedule_resume_skips_automatic_cleanup_and_resets_upload_history(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(pilot, "load_pilot_config", AutomationConfig)
    manager = pilot.PilotManager()
    manager.schedule = pilot_schedule.PilotSchedule(state_path=tmp_path / "schedule_state.json")
    manager.schedule._paused_hashes.add("a" * 40)
    manager.config.cleanup.enabled = True
    manager.config.schedule.quiet_hours_enabled = True
    manager.cleanup_tracker.upload_history["a" * 40] = [(1000.0, 1024)]
    monkeypatch.setattr(
        pilot,
        "datetime",
        SimpleNamespace(now=lambda tz: datetime(2026, 12, 8, 10, tzinfo=tz)),
    )
    login = AsyncMock(return_value="sid")
    monkeypatch.setattr(pilot, "qb_login", login)

    await manager.run_cleanup_cycle()

    assert manager.schedule.has_pending_resume() is True
    login.assert_not_awaited()
    assert manager.cleanup_tracker.upload_history == {}


@pytest.mark.asyncio
async def test_phase2_cleanup_skips_paused_torrents(monkeypatch, tmp_path):
    monkeypatch.setattr(pilot, "load_pilot_config", AutomationConfig)
    manager = pilot.PilotManager()
    manager.schedule = pilot_schedule.PilotSchedule(state_path=tmp_path / "schedule_state.json")
    manager.config.cleanup.enabled = True
    manager.config.cleanup.min_seed_time_hours = 24
    manager.config.cleanup.min_upload_speed_kbps = 200
    manager.config.download.save_path = "/downloads/mt_free_farm"
    monkeypatch.setattr(
        pilot,
        "datetime",
        SimpleNamespace(now=lambda tz: datetime(2026, 12, 8, 12, tzinfo=tz)),
    )
    paused_hash = "b" * 40
    paused_task = {
        "hash": paused_hash,
        "name": "Paused Mature Seed",
        "tags": "PILOT,MTID:12345",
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
    monkeypatch.setattr(pilot, "qb_login", AsyncMock(return_value="sid"))
    monkeypatch.setattr(pilot, "qb_get_torrents", AsyncMock(return_value=[paused_task]))
    monkeypatch.setattr(manager.rule_engine, "evaluate_cleanup", Mock(return_value=(False, "keep")))
    speed_mock = Mock(return_value=0.0)
    monkeypatch.setattr(manager.cleanup_tracker, "get_sliding_window_speed", speed_mock)
    delete_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(manager, "_delete_task", delete_mock)

    await manager.run_cleanup_cycle()

    speed_mock.assert_not_called()
    delete_mock.assert_not_awaited()

