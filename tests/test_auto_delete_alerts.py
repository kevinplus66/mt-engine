import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import app.state as state
from app.config import BEIJING_TZ
from app.core import alerts
import app.services.qbittorrent as qb_service
from app.constants import QB_TAG_RADAR
from app.models import DownloadRequest
from app.routes import torrents as torrents_routes
from app.services import pilot_history


@pytest.fixture(autouse=True)
def reset_alert_state(monkeypatch, tmp_path):
    monkeypatch.setattr(pilot_history, "DB_PATH", tmp_path / "pilot_history.db")
    pilot_history.init_database()
    state.auto_delete_enabled = True
    state.known_free_torrent_ids.clear()
    state.sent_alerts.clear()
    state.user_torrent_status = {"seeding": {}, "leeching": {}}

    monkeypatch.setattr(alerts, "QBITTORRENT_URL", "http://qbittorrent")
    monkeypatch.setattr(alerts, "PUSHPLUS_TOKEN", "")
    monkeypatch.setattr(alerts, "can_send_alert", lambda *_args, **_kwargs: True)

    yield

    state.auto_delete_enabled = True
    state.known_free_torrent_ids.clear()
    state.sent_alerts.clear()
    state.user_torrent_status = {"seeding": {}, "leeching": {}}


def _free_torrent(torrent_id: str, minutes_remaining: int = 60) -> dict:
    end_time = datetime.now(BEIJING_TZ).replace(tzinfo=None) + timedelta(
        minutes=minutes_remaining
    )
    return {
        "id": torrent_id,
        "name": f"Torrent {torrent_id}",
        "discount": "FREE",
        "discount_end_time": end_time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _cached_leeching_torrent(torrent_id: str, minutes_remaining: int = 5) -> None:
    end_time = datetime.now(BEIJING_TZ).replace(tzinfo=None) + timedelta(
        minutes=minutes_remaining
    )
    state.user_torrent_status["leeching"][torrent_id] = {
        "peer": {"downloaded": 42},
        "torrent": {
            "name": f"Cached torrent {torrent_id}",
            "size": 100,
            "status": {
                "discount": "FREE",
                "discountEndTime": end_time.strftime("%Y-%m-%d %H:%M:%S"),
            },
        },
    }


def _downloading_task(torrent_hash: str = "hash-123") -> dict:
    return {
        "hash": torrent_hash,
        "name": "Pilot downloading task",
        "state": "downloading",
        "progress": 0.42,
        "tags": "PILOT, MTID:123",
    }


async def _sid():
    return "sid"


def _install_mteam_tracker_lookup(monkeypatch, torrents, hash_to_mteam_id):
    async def fake_get_torrents(_sid, *, strict=False, torrent_hash=None):
        return torrents

    async def fake_get_torrent_trackers(torrent_hash, _sid):
        mteam_id = hash_to_mteam_id.get(torrent_hash)
        return [{"mteam_id": mteam_id}] if mteam_id else []

    monkeypatch.setattr(qb_service, "qb_get_torrents", fake_get_torrents)
    monkeypatch.setattr(alerts, "qb_get_torrents", fake_get_torrents)
    monkeypatch.setattr(qb_service, "qb_get_torrent_trackers", fake_get_torrent_trackers)
    monkeypatch.setattr(
        qb_service,
        "extract_mteam_id_from_trackers",
        lambda trackers: trackers[0]["mteam_id"] if trackers else None,
    )


@pytest.mark.asyncio
async def test_auto_delete_does_not_delete_untagged_tracker_match(monkeypatch):
    deleted = []
    torrents = [{"hash": "hash-manual", "name": "Manual M-Team torrent", "tags": ""}]
    _install_mteam_tracker_lookup(monkeypatch, torrents, {"hash-manual": "123"})

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    found_hash = await qb_service.qb_find_torrent_by_mteam_id("123", "sid")
    assert found_hash == "hash-manual"

    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    deleted_successfully, torrent_found, login_success, sid = (
        await alerts._try_auto_delete(
            "123",
            "免费即将到期",
            "sid",
        )
    )

    assert (deleted_successfully, torrent_found, login_success, sid) == (
        False,
        False,
        True,
        "sid",
    )
    assert deleted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("managed_tag", ["声呐做种", "PILOT"])
async def test_auto_delete_deletes_exact_managed_tracker_match(monkeypatch, managed_tag):
    deleted = []
    torrents = [
        {"hash": "hash-manual", "name": "Manual M-Team torrent", "tags": ""},
        {**_downloading_task("hash-managed"), "tags": managed_tag},
    ]
    _install_mteam_tracker_lookup(
        monkeypatch,
        torrents,
        {"hash-manual": "123", "hash-managed": "123"},
    )

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    deleted_successfully, torrent_found, login_success, sid = (
        await alerts._try_auto_delete(
            "123",
            "免费即将到期",
            "sid",
        )
    )

    assert (deleted_successfully, torrent_found, login_success, sid) == (
        True,
        True,
        True,
        "sid",
    )
    assert deleted == [("hash-managed", "sid", True)]


@pytest.mark.asyncio
async def test_auto_delete_skips_radar_download(monkeypatch):
    """RADAR (雷达下载) downloads are user-requested content, not free-farming
    seeds. Free expiry must never auto-delete them, even when the M-Team tracker
    id matches a downloading RADAR torrent."""
    deleted = []
    torrents = [
        {"hash": "hash-radar", "name": "RADAR download", "tags": "雷达下载"},
    ]
    _install_mteam_tracker_lookup(monkeypatch, torrents, {"hash-radar": "123"})

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    deleted_successfully, torrent_found, login_success, sid = (
        await alerts._try_auto_delete(
            "123",
            "免费即将到期",
            "sid",
        )
    )

    assert (deleted_successfully, torrent_found, login_success, sid) == (
        False,
        False,
        True,
        "sid",
    )
    assert deleted == []



@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tags",
    [
        "雷达下载, PILOT",
        "PILOT, 雷达下载",
        "声呐做种, 雷达下载",
    ],
)
async def test_auto_delete_skips_mixed_radar_tags_cached_lookup(monkeypatch, tags):
    deleted = []
    torrents = [
        {"hash": "hash-mixed", "name": "Mixed RADAR download", "tags": tags},
    ]
    _install_mteam_tracker_lookup(monkeypatch, torrents, {"hash-mixed": "123"})

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    deleted_successfully, torrent_found, login_success, sid = (
        await alerts._try_auto_delete(
            "123",
            "免费即将到期",
            "sid",
        )
    )

    assert (deleted_successfully, torrent_found, login_success, sid) == (
        False,
        False,
        True,
        "sid",
    )
    assert deleted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tags",
    [
        "雷达下载, PILOT",
        "PILOT, 雷达下载",
        "声呐做种, 雷达下载",
    ],
)
async def test_auto_delete_skips_mixed_radar_tags_live_candidates(monkeypatch, tags):
    deleted = []

    async def fake_get_torrents(_sid, *, strict=False, torrent_hash=None):
        task = _downloading_task("hash-mixed")
        task["name"] = "Mixed RADAR download"
        task["tags"] = tags
        return [task]

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", fake_get_torrents)
    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    await alerts.check_emergency_alerts([_free_torrent("123", minutes_remaining=5)])

    assert deleted == []

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tags", ["PILOTING", "manual-PILOT", "声呐做种中", "雷达下载中"]
)
async def test_auto_delete_rejects_substring_managed_tags(monkeypatch, tags):
    deleted = []
    torrents = [
        {"hash": "hash-substring", "name": "Substring tag torrent", "tags": tags}
    ]
    _install_mteam_tracker_lookup(monkeypatch, torrents, {"hash-substring": "123"})

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    found_hash = await qb_service.qb_find_torrent_by_mteam_id("123", "sid")
    assert found_hash == "hash-substring"

    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    deleted_successfully, torrent_found, login_success, sid = (
        await alerts._try_auto_delete(
            "123",
            "免费即将到期",
            "sid",
        )
    )

    assert (deleted_successfully, torrent_found, login_success, sid) == (
        False,
        False,
        True,
        "sid",
    )
    assert deleted == []


@pytest.mark.asyncio
async def test_auto_delete_expiring_free_torrent_without_pushplus(monkeypatch):
    deleted = []

    async def fake_get_torrents(_sid, *, strict=False, torrent_hash=None):
        return [_downloading_task()]

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", fake_get_torrents)
    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    await alerts.check_emergency_alerts([_free_torrent("123", minutes_remaining=5)])

    assert deleted == [("hash-123", "sid", True)]


@pytest.mark.asyncio
async def test_auto_delete_expired_current_free_torrent_without_pushplus(monkeypatch):
    deleted = []

    async def fake_get_torrents(_sid, *, strict=False, torrent_hash=None):
        return [_downloading_task()]

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", fake_get_torrents)
    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    await alerts.check_emergency_alerts([_free_torrent("123", minutes_remaining=-1)])

    assert deleted == [("hash-123", "sid", True)]


@pytest.mark.asyncio
async def test_expiry_only_deletes_absent_cached_expired_free_torrent(monkeypatch):
    _cached_leeching_torrent("123", minutes_remaining=-1)
    deleted = []

    async def fake_get_torrents(_sid, *, strict=False, torrent_hash=None):
        return [_downloading_task("hash-cached")] if torrent_hash == "hash-cached" else []

    async def fake_find(
        torrent_id, sid, managed_only=False, allowed_tags=None, excluded_tags=None
    ):
        assert (torrent_id, sid, managed_only) == ("123", "sid", True)
        assert allowed_tags == alerts.AUTO_DELETE_TAGS
        assert excluded_tags == {QB_TAG_RADAR}
        return "hash-cached"

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", fake_get_torrents)
    monkeypatch.setattr(alerts, "qb_find_torrent_by_mteam_id", fake_find)
    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    await alerts.check_emergency_alerts([], expiry_only=True)

    assert deleted == [("hash-cached", "sid", True)]


@pytest.mark.asyncio
async def test_auto_delete_when_known_free_torrent_disappears(monkeypatch):
    state.known_free_torrent_ids.add("123")
    deleted = []

    async def fake_get_torrents(_sid, *, strict=False, torrent_hash=None):
        return [_downloading_task()]

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", fake_get_torrents)
    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    await alerts.check_emergency_alerts([_free_torrent("999", minutes_remaining=60)])

    assert deleted == [("hash-123", "sid", True)]


@pytest.mark.asyncio
async def test_expiry_only_deletes_absent_cached_free_torrent(monkeypatch):
    _cached_leeching_torrent("123", minutes_remaining=5)
    deleted = []

    async def fake_get_torrents(_sid, *, strict=False, torrent_hash=None):
        return [_downloading_task("hash-cached")] if torrent_hash == "hash-cached" else []

    async def fake_find(
        torrent_id, sid, managed_only=False, allowed_tags=None, excluded_tags=None
    ):
        assert (torrent_id, sid, managed_only) == ("123", "sid", True)
        assert allowed_tags == alerts.AUTO_DELETE_TAGS
        assert excluded_tags == {QB_TAG_RADAR}
        return "hash-cached"

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", fake_get_torrents)
    monkeypatch.setattr(alerts, "qb_find_torrent_by_mteam_id", fake_find)
    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    await alerts.check_emergency_alerts([], expiry_only=True)

    assert deleted == [("hash-cached", "sid", True)]


@pytest.mark.asyncio
async def test_partial_membership_deletes_absent_cached_expiring_free_torrent(monkeypatch):
    _cached_leeching_torrent("123", minutes_remaining=5)
    deleted = []

    async def fake_get_torrents(_sid, *, strict=False, torrent_hash=None):
        return [_downloading_task("hash-cached")] if torrent_hash == "hash-cached" else []

    async def fake_find(
        torrent_id, sid, managed_only=False, allowed_tags=None, excluded_tags=None
    ):
        assert (torrent_id, sid, managed_only) == ("123", "sid", True)
        assert allowed_tags == alerts.AUTO_DELETE_TAGS
        assert excluded_tags == {QB_TAG_RADAR}
        return "hash-cached"

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", fake_get_torrents)
    monkeypatch.setattr(alerts, "qb_find_torrent_by_mteam_id", fake_find)
    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    await alerts.check_emergency_alerts(
        [_free_torrent("999", minutes_remaining=60)],
        current_free_membership_complete=False,
    )

    assert deleted == [("hash-cached", "sid", True)]


@pytest.mark.asyncio
async def test_partial_membership_does_not_delete_known_free_absent_from_page(monkeypatch):
    state.known_free_torrent_ids.add("123")
    deleted = []

    async def fake_get_torrents(_sid, *, strict=False, torrent_hash=None):
        return [_downloading_task()]

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", fake_get_torrents)
    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    await alerts.check_emergency_alerts(
        [_free_torrent("999", minutes_remaining=60)],
        current_free_membership_complete=False,
    )

    assert deleted == []


@pytest.mark.asyncio
async def test_auto_delete_disabled_does_not_delete(monkeypatch):
    state.auto_delete_enabled = False
    deleted = []

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", lambda *_args: [_downloading_task()])
    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    await alerts.check_emergency_alerts([_free_torrent("123", minutes_remaining=5)])

    assert deleted == []


@pytest.mark.asyncio
async def test_auto_delete_expiring_free_torrent_retries_during_alert_cooldown(monkeypatch):
    deleted = []
    sent = []

    async def fake_get_torrents(_sid, *, strict=False, torrent_hash=None):
        return [_downloading_task()]

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    async def fake_send(title, content):
        sent.append((title, content))
        return True

    monkeypatch.setattr(alerts, "PUSHPLUS_TOKEN", "token")
    monkeypatch.setattr(alerts, "can_send_alert", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(alerts, "send_pushplus_alert", fake_send)
    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", fake_get_torrents)
    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    await alerts.check_emergency_alerts([_free_torrent("123", minutes_remaining=5)])

    assert deleted == [("hash-123", "sid", True)]
    assert sent == []


@pytest.mark.asyncio
async def test_auto_delete_changed_free_torrent_retries_during_alert_cooldown(monkeypatch):
    state.known_free_torrent_ids.add("123")
    deleted = []
    sent = []

    async def fake_get_torrents(_sid, *, strict=False, torrent_hash=None):
        return [_downloading_task()]

    async def fake_delete(torrent_hash, sid, delete_files=False):
        deleted.append((torrent_hash, sid, delete_files))
        return True

    async def fake_send(title, content):
        sent.append((title, content))
        return True

    monkeypatch.setattr(alerts, "PUSHPLUS_TOKEN", "token")
    monkeypatch.setattr(alerts, "can_send_alert", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(alerts, "send_pushplus_alert", fake_send)
    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", fake_get_torrents)
    monkeypatch.setattr(alerts, "qb_delete_torrent", fake_delete)

    await alerts.check_emergency_alerts([_free_torrent("999", minutes_remaining=60)])

    assert deleted == [("hash-123", "sid", True)]
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("qb_state", "progress"),
    [("downloading", 1.0)] + [(qb_state, 0.42) for qb_state in alerts.COMPLETED_STATES],
)
async def test_live_completion_vetoes_hourly_candidate(monkeypatch, qb_state, progress):
    _cached_leeching_torrent("123", minutes_remaining=-1)
    # Even an unmanaged completed copy vetoes the stale site entry.
    task = {**_downloading_task(), "state": qb_state, "progress": progress, "tags": "MTID:123"}
    attempt_delete = AsyncMock()
    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", AsyncMock(return_value=[task]))
    monkeypatch.setattr(alerts, "_try_auto_delete", attempt_delete)

    await alerts.check_emergency_alerts([], expiry_only=True)

    attempt_delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_completed_torrent_vetoes_hourly_candidate_via_tracker(monkeypatch):
    _cached_leeching_torrent("123", minutes_remaining=-1)
    task = {**_downloading_task(), "state": "uploading", "tags": ""}
    _install_mteam_tracker_lookup(monkeypatch, [task], {"hash-123": "123"})
    attempt_delete = AsyncMock()
    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "_try_auto_delete", attempt_delete)

    await alerts.check_emergency_alerts([], expiry_only=True)

    attempt_delete.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fresh_task",
    [
        {**_downloading_task(), "progress": 1.0},
        {**_downloading_task(), "state": "stoppedUP"},
        {**_downloading_task(), "state": "unknown"},
        {**_downloading_task(), "progress": None},
        {**_downloading_task(), "progress": "NaN"},
        {**_downloading_task(), "tags": "MTID:123"},
        {**_downloading_task(), "tags": "PILOT, 雷达下载, MTID:123"},
        _downloading_task("different-hash"),
        None,
    ],
)
async def test_auto_delete_revalidates_exact_hash_and_only_logs_on_veto(monkeypatch, fresh_task):
    get_torrents = AsyncMock(side_effect=[[_downloading_task()], [fresh_task] if fresh_task else []])
    delete = AsyncMock()
    send = AsyncMock()
    monkeypatch.setattr(alerts, "PUSHPLUS_TOKEN", "token")
    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", get_torrents)
    monkeypatch.setattr(alerts, "qb_delete_torrent", delete)
    monkeypatch.setattr(alerts, "send_pushplus_alert", send)

    await alerts.check_emergency_alerts([_free_torrent("123", minutes_remaining=4)])

    get_torrents.assert_awaited_with("sid", strict=True, torrent_hash="hash-123")
    delete.assert_not_awaited()
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_qb_recheck_filters_torrents_on_server_by_hash(monkeypatch):
    response = SimpleNamespace(status_code=200, json=lambda: [_downloading_task()])
    get = AsyncMock(return_value=response)
    monkeypatch.setattr(qb_service, "_get_qb_with_retry", get)

    assert await qb_service.qb_get_torrents("sid", torrent_hash="hash-123") == [_downloading_task()]

    get.assert_awaited_once_with("sid", "api/v2/torrents/info", params={"hashes": "hash-123"})


@pytest.mark.asyncio
@pytest.mark.parametrize("qb_state", ["stoppedDL", "allocating", "forcedMetaDL"])
async def test_qb5_managed_download_uses_mtid_and_persisted_expiry_after_restart(monkeypatch, qb_state):
    task = {**_downloading_task(), "state": qb_state}
    tracker_lookup = AsyncMock(side_effect=AssertionError("MTID should resolve without tracker lookup"))
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", AsyncMock(return_value=[task]))
    monkeypatch.setattr(qb_service, "qb_get_torrent_trackers", tracker_lookup)
    monkeypatch.setattr(alerts, "qb_delete_torrent", delete)
    assert pilot_history.record_tracked_free_torrent(
        "123", _free_torrent("123", minutes_remaining=-1)["discount_end_time"],
    )

    await alerts.check_emergency_alerts([], expiry_only=True)

    assert state.known_free_torrent_ids == set()
    tracker_lookup.assert_not_awaited()
    delete.assert_awaited_once_with("hash-123", "sid", delete_files=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("permanent_offer", [False, True])
async def test_current_free_deadline_replaces_tracked_deadline(monkeypatch, permanent_offer):
    pilot_history.record_tracked_free_torrent("123", _free_torrent("123", -1)["discount_end_time"])
    current_offer = _free_torrent("123", 60)
    if permanent_offer:
        current_offer["discount_end_time"] = None
    delete = AsyncMock()
    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", AsyncMock(return_value=[_downloading_task()]))
    monkeypatch.setattr(alerts, "qb_delete_torrent", delete)

    await alerts.check_emergency_alerts([current_offer], expiry_only=True)

    assert pilot_history.get_tracked_free_torrents() == {"123": current_offer["discount_end_time"]}
    delete.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("discount", ["NORMAL", "PERCENT_50", None])
async def test_hourly_discount_can_confirm_paid_during_expiry_only(monkeypatch, discount):
    _cached_leeching_torrent("123", minutes_remaining=90)
    state.user_torrent_status["leeching"]["123"]["torrent"]["status"]["discount"] = discount
    pilot_history.record_tracked_free_torrent("123", _free_torrent("123", 90)["discount_end_time"])
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", AsyncMock(return_value=[_downloading_task()]))
    monkeypatch.setattr(alerts, "qb_delete_torrent", delete)

    # A previous page-one snapshot may still report the offer as free.
    await alerts.check_emergency_alerts([_free_torrent("123", 90)], expiry_only=True)

    if discount is None:
        delete.assert_not_awaited()
    else:
        delete.assert_awaited_once_with("hash-123", "sid", delete_files=True)


@pytest.mark.asyncio
async def test_local_expiry_loop_checks_even_with_empty_free_cache(monkeypatch):
    from app import main

    check = AsyncMock()
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
    monkeypatch.setattr(main, "check_emergency_alerts", check)
    monkeypatch.setattr(state, "cached_data", {"torrents": []})
    monkeypatch.setattr(main.asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await main.background_check_free_expiry()

    assert check.await_count == 2
    check.assert_awaited_with([], expiry_only=True)
    assert [call.args for call in sleep.await_args_list] == [(60,), (60,)]


@pytest.fixture
def sonar_download(monkeypatch):
    monkeypatch.setattr(torrents_routes, "QBITTORRENT_URL", "http://qbittorrent")
    monkeypatch.setattr(torrents_routes, "QBITTORRENT_USER", "user")
    monkeypatch.setattr(torrents_routes, "QBITTORRENT_PASSWORD", "password")
    monkeypatch.setattr(torrents_routes, "qb_login", _sid)
    monkeypatch.setattr(torrents_routes, "qb_find_torrent_by_mteam_id", AsyncMock(return_value=None))
    monkeypatch.setattr(torrents_routes, "download_torrent_file", AsyncMock(return_value=b"torrent"))
    monkeypatch.setattr(torrents_routes, "qb_add_torrent_file", AsyncMock(return_value=True))
    monkeypatch.setattr(torrents_routes, "load_pilot_config", lambda: SimpleNamespace(
        download=SimpleNamespace(save_path="/downloads/pilot"),
    ))
    monkeypatch.setattr(state, "cached_data", {"torrents": [_free_torrent("123")]})

    async def download():
        return await torrents_routes.api_download_torrent(
            SimpleNamespace(client=None), DownloadRequest(id="123"), lambda _ip: True,
        )

    return download


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("minutes", "discount", "error"),
    [(-1, "FREE", "free_offer_expired"), (60, "NORMAL", "torrent_not_free")],
)
async def test_sonar_rejects_confirmed_expired_or_paid_offer(sonar_download, minutes, discount, error):
    state.cached_data["torrents"] = [{**_free_torrent("123", minutes), "discount": discount}]

    result = await sonar_download()

    assert result["error"] == error
    assert result["message"]
    torrents_routes.download_torrent_file.assert_not_awaited()
    torrents_routes.qb_add_torrent_file.assert_not_awaited()
    assert pilot_history.get_tracked_free_torrents() == {}


@pytest.mark.asyncio
async def test_sonar_rechecks_offer_after_fetching_torrent_file(sonar_download):
    async def download_after_expiry(_torrent_id):
        state.cached_data["torrents"] = [_free_torrent("123", -1)]
        return b"torrent"

    torrents_routes.download_torrent_file.side_effect = download_after_expiry

    assert (await sonar_download())["error"] == "free_offer_expired"
    torrents_routes.qb_add_torrent_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("added", [True, False])
async def test_sonar_records_free_deadline_only_on_success(sonar_download, added):
    torrents_routes.qb_add_torrent_file.return_value = added
    deadline = state.cached_data["torrents"][0]["discount_end_time"]

    assert (await sonar_download())["success"] is added
    assert pilot_history.get_tracked_free_torrents() == ({"123": deadline} if added else {})


@pytest.mark.asyncio
async def test_auto_delete_recheck_query_error_sends_alert_without_deleting(monkeypatch):
    get_torrents = AsyncMock(
        side_effect=[[_downloading_task()], qb_service.QBQueryError("HTTP 502")]
    )
    delete = AsyncMock()
    send = AsyncMock()
    monkeypatch.setattr(alerts, "PUSHPLUS_TOKEN", "token")
    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(alerts, "qb_get_torrents", get_torrents)
    monkeypatch.setattr(alerts, "qb_delete_torrent", delete)
    monkeypatch.setattr(alerts, "send_pushplus_alert", send)

    await alerts.check_emergency_alerts([_free_torrent("123", minutes_remaining=4)])

    delete.assert_not_awaited()
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_fresh_free_overrides_stale_normal_hourly_cache(monkeypatch):
    state.user_torrent_status["leeching"] = {
        "123": {
            "peer": {"downloaded": 40, "uploaded": 0},
            "torrent": {"name": "Cached Paid", "size": 100, "status": {"discount": "NORMAL"}},
        }
    }
    delete = AsyncMock()
    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(
        alerts,
        "qb_get_torrents",
        AsyncMock(side_effect=[[_downloading_task()], [_downloading_task()]]),
    )
    monkeypatch.setattr(alerts, "qb_delete_torrent", delete)

    await alerts.check_emergency_alerts(
        [_free_torrent("123", minutes_remaining=120)],
        expiry_only=False,
    )

    delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_discount_end_time_field_does_not_clobber_persisted_deadline(monkeypatch):
    expired_deadline = (datetime.now(BEIJING_TZ) - timedelta(minutes=2)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    pilot_history.record_tracked_free_torrent("123", expired_deadline)
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(alerts, "qb_login", _sid)
    monkeypatch.setattr(
        alerts,
        "qb_get_torrents",
        AsyncMock(side_effect=[[_downloading_task()], [_downloading_task()]]),
    )
    monkeypatch.setattr(alerts, "qb_delete_torrent", delete)

    torrent_without_end_field = {
        "id": "123",
        "name": "Missing End Field",
        "discount": "FREE",
        "discount_end_time": None,
        "discount_end_time_present": False,
    }
    await alerts.check_emergency_alerts([torrent_without_end_field], expiry_only=False)

    assert pilot_history.get_tracked_free_torrents()["123"] == expired_deadline
    delete.assert_awaited_once_with("hash-123", "sid", delete_files=True)


@pytest.mark.asyncio
async def test_sonar_rejects_unknown_offer_and_invalid_deadline(sonar_download):
    state.cached_data["torrents"] = []
    assert (await sonar_download())["error"] == "torrent_not_free"

    state.cached_data["torrents"] = [
        {"id": "123", "name": "Bad Date", "discount": "FREE", "discount_end_time": "not-a-date"}
    ]
    assert (await sonar_download())["error"] == "free_offer_expired"
    torrents_routes.qb_add_torrent_file.assert_not_awaited()


def test_seeding_task_with_missing_progress_is_not_zombie_download():
    from app.core.rules import RuleEngine
    from app.models import AutomationConfig

    engine = RuleEngine(AutomationConfig())
    task = {
        "hash": "seed-no-progress",
        "state": "uploading",
        "added_on": 0,
        "seeding_time": 0,
        "ratio": 0.5,
        "dlspeed": 0,
        "upspeed": 5_000_000,
    }
    should_delete, reason = engine.evaluate_cleanup(task)
    assert should_delete is False
    assert "Zombie" not in reason


def test_stale_24h_boundary_sample_is_dropped_by_cleanup_tracker(monkeypatch):
    from app.core import pilot_cleanup

    tracker = pilot_cleanup.PilotCleanupTracker()
    now = 1_700_000_000.0
    tracker.upload_history["h1"] = [
        (now - 86400, 0),
        (now - 1200, 100 * 1024 * 1024),
    ]
    monkeypatch.setattr(pilot_cleanup.time, "time", lambda: now)

    speed = tracker.get_sliding_window_speed(
        {"hash": "h1", "uploaded": 100 * 1024 * 1024 + 1200 * 1024 * 1024},
        window_minutes=30,
    )
    assert speed == -1
    assert all(ts >= now - 3600 for ts, _ in tracker.upload_history["h1"])
