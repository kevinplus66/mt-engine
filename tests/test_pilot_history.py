"""PILOT 种子生命周期历史记录测试"""

import sqlite3

import pytest

from app.core import pilot as pilot_core
from app.models import AutomationConfig
from app.services import pilot_history


@pytest.fixture()
def history_db(tmp_path, monkeypatch):
    """把历史库指到临时路径并初始化"""
    db_path = tmp_path / "pilot_history.db"
    monkeypatch.setattr(pilot_history, "DB_PATH", db_path)
    pilot_history.init_database()
    return db_path


def _rows(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM torrent_lifecycle")]
    finally:
        conn.close()


def test_cleanup_cooldowns_persist_and_filter_expiration(history_db, monkeypatch):
    now = 1_700_000_000
    monkeypatch.setattr(pilot_history.time, "time", lambda: now)
    assert pilot_history.get_active_cleanup_cooldowns() == {}
    assert pilot_history.record_cleanup_cooldown("expired", now + 60)
    assert pilot_history.record_cleanup_cooldown("active", now + 300)
    assert pilot_history.record_cleanup_cooldown("active", now + 600)
    assert pilot_history.record_cleanup_cooldown("active", now + 180)

    now += 60
    pilot_history.init_database()

    assert pilot_history.get_active_cleanup_cooldowns() == {"active": now + 540}
    assert _rows(history_db) == []


def test_grab_and_delete_outcome_roundtrip(history_db):
    assert pilot_history.record_grab(
        "mt-1",
        name="Free Torrent",
        hash="hash-1",
        size_bytes=20 * 1024**3,
        discount="FREE",
        free_hours_remaining=36.0,
        seeders=5,
        leechers=120,
        score=0.75,
        decision_reason="Score: 0.75",
    )

    rows = _rows(history_db)
    assert len(rows) == 1
    assert rows[0]["mteam_id"] == "mt-1"
    assert rows[0]["seeders"] == 5
    assert rows[0]["deleted_at"] is None

    assert pilot_history.record_delete_outcome(
        mteam_id="mt-1",
        uploaded_bytes=42 * 1024**3,
        ratio=2.1,
        delete_reason="Low speed: 10.0 KB/s",
    )

    rows = _rows(history_db)
    assert rows[0]["deleted_at"] is not None
    assert rows[0]["uploaded_bytes"] == 42 * 1024**3
    assert rows[0]["ratio"] == pytest.approx(2.1)
    assert rows[0]["delete_reason"] == "Low speed: 10.0 KB/s"


def test_delete_outcome_falls_back_to_hash(history_db):
    pilot_history.record_grab("mt-2")

    # 只有 qB hash、没有 mteam tag 时按 hash 匹配并回填
    assert pilot_history.record_delete_outcome(
        hash="hash-fallback",
        uploaded_bytes=1024,
        ratio=0.5,
        delete_reason="Dead seed",
    )
    row = _rows(history_db)[0]
    assert row["hash"] == "hash-fallback"
    assert row["deleted_at"] is not None


def test_delete_outcome_ignores_unknown_and_closed_records(history_db):
    pilot_history.record_grab("mt-3")
    pilot_history.record_delete_outcome(mteam_id="mt-3", uploaded_bytes=1)

    # 已关闭的记录不应被再次更新
    assert not pilot_history.record_delete_outcome(mteam_id="mt-3")
    # 未知 id 不应创建或修改任何行
    assert not pilot_history.record_delete_outcome(mteam_id="unknown")
    assert len(_rows(history_db)) == 1


def test_cleanup_removes_only_expired_rows(history_db):
    pilot_history.record_grab("old")
    pilot_history.record_grab("recent")

    conn = sqlite3.connect(history_db)
    old_ts = pilot_history.RETENTION_DAYS + 10
    conn.execute(
        "UPDATE torrent_lifecycle SET grabbed_at = grabbed_at - ? WHERE mteam_id = 'old'",
        (old_ts * 86400,),
    )
    conn.commit()
    conn.close()

    assert pilot_history.cleanup_old_data() == 1
    remaining = {r["mteam_id"] for r in _rows(history_db)}
    assert remaining == {"recent"}


def test_tracked_free_deadlines_upgrade_and_upsert(history_db):
    assert pilot_history.record_grab("existing")
    with sqlite3.connect(history_db) as conn:
        conn.execute("DROP TABLE tracked_free_torrents")
    pilot_history.init_database()

    assert pilot_history.record_tracked_free_torrent("123", "2026-12-07 12:00:00")
    assert pilot_history.record_tracked_free_torrent("123", "2026-12-08 12:00:00")
    assert pilot_history.record_tracked_free_torrent("456", None)

    assert pilot_history.get_tracked_free_torrents() == {"123": "2026-12-08 12:00:00", "456": None}
    assert [row["mteam_id"] for row in _rows(history_db)] == ["existing"]


def test_tracked_free_cleanup_uses_record_age_instead_of_deadline(history_db):
    pilot_history.record_tracked_free_torrent("old", None)
    pilot_history.record_tracked_free_torrent("recently_expired", "2026-12-07 12:00:00")
    with sqlite3.connect(history_db) as conn:
        conn.execute("UPDATE tracked_free_torrents SET updated_at = 0 WHERE mteam_id = 'old'")

    assert pilot_history.cleanup_old_data() == 1
    assert pilot_history.get_tracked_free_torrents() == {"recently_expired": "2026-12-07 12:00:00"}


@pytest.mark.asyncio()
async def test_download_torrent_records_grab(monkeypatch, history_db):
    async def fake_download_torrent_file(tid):
        return b"d8:announce4:infoe"

    async def fake_qb_add_torrent_file(content, sid, **kwargs):
        return True

    monkeypatch.setattr(pilot_core, "download_torrent_file", fake_download_torrent_file)
    monkeypatch.setattr(pilot_core, "qb_add_torrent_file", fake_qb_add_torrent_file)

    from datetime import datetime, timedelta
    from app.utils import BEIJING_TZ

    future_end = (datetime.now(BEIJING_TZ) + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    manager = pilot_core.PilotManager()
    manager.config = AutomationConfig.model_validate(
        {"download": {"save_path": "/downloads/pilot-history"}}
    )
    result = await manager._download_torrent(
        {
            "id": "torrent-grab",
            "name": "Grabbed Torrent",
            "size": 30 * 1024**3,
            "discount": "_2X_FREE",
            "discount_end_time": future_end,
            "remaining": {"hours": 24},
            "seeders": 3,
            "leechers": 150,
            "_pilot_decision_reason": "Score: 0.9",
        },
        "sid",
        0.9,
    )

    assert result is True
    rows = _rows(history_db)
    assert len(rows) == 1
    assert rows[0]["mteam_id"] == "torrent-grab"
    assert rows[0]["discount"] == "_2X_FREE"
    assert rows[0]["free_hours_remaining"] == pytest.approx(24, abs=0.05)
    assert rows[0]["score"] == pytest.approx(0.9)
    assert rows[0]["decision_reason"] == "Score: 0.9"
    assert pilot_history.get_tracked_free_torrents() == {"torrent-grab": future_end}


@pytest.mark.asyncio()
async def test_failed_add_does_not_record_grab(monkeypatch, history_db):
    async def fake_download_torrent_file(tid):
        return b"d8:announce4:infoe"

    async def fake_qb_add_torrent_file(content, sid, **kwargs):
        return False

    monkeypatch.setattr(pilot_core, "download_torrent_file", fake_download_torrent_file)
    monkeypatch.setattr(pilot_core, "qb_add_torrent_file", fake_qb_add_torrent_file)

    manager = pilot_core.PilotManager()
    manager.config = AutomationConfig.model_validate(
        {"download": {"save_path": "/downloads/pilot-history"}}
    )
    result = await manager._download_torrent(
        {"id": "torrent-fail", "discount": "FREE", "discount_end_time": "2026-12-08 12:00:00"},
        "sid", 0.5,
    )

    assert result is False
    assert _rows(history_db) == []
    assert pilot_history.get_tracked_free_torrents() == {}
