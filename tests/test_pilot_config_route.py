import json
import runpy

import pytest
from fastapi.testclient import TestClient

import app.main as main
import app.state as state
from app.core import pilot_config_store
from app.models import AutomationConfig
from app.routes import pilot as pilot_routes


@pytest.fixture
def config_path(monkeypatch, tmp_path):
    path = tmp_path / "pilot.json"
    monkeypatch.setattr(pilot_config_store, "CONFIG_PATH", path)
    monkeypatch.delenv("PILOT_SAVE_PATH", raising=False)
    return path


@pytest.mark.asyncio
async def test_update_config_persists_and_rebuilds_rule_engine(config_path):
    original_config = pilot_routes.pilot_manager.config
    original_rule_engine = pilot_routes.pilot_manager.rule_engine

    new_config = AutomationConfig()
    new_config.download.enabled = False
    new_config.download.max_active_tasks = 7
    new_config.download.interval_seconds = 180
    new_config.download.save_path = "/downloads/pilot-test"
    new_config.download.rules.min_size_gb = 12.5
    new_config.download.rules.include_keywords = ["remux", "uhd"]
    new_config.cleanup.enabled = False
    new_config.cleanup.min_share_ratio = 1.5
    new_config.cleanup.elimination_ratio = 1
    new_config.enable_notification = False

    try:
        response = await pilot_routes.update_config(new_config)

        assert response == {
            "status": "ok",
            "message": "Configuration updated successfully",
        }
        assert json.loads(config_path.read_text(encoding="utf-8")) == new_config.model_dump()
        assert pilot_config_store.load_pilot_config() == new_config
        assert pilot_routes.pilot_manager.config == new_config
        assert pilot_routes.pilot_manager.rule_engine is not original_rule_engine
        assert pilot_routes.pilot_manager.rule_engine.config == new_config
        assert pilot_routes.pilot_manager.rule_engine.config is pilot_routes.pilot_manager.config
    finally:
        pilot_routes.pilot_manager.config = original_config
        pilot_routes.pilot_manager.rule_engine = original_rule_engine


@pytest.mark.parametrize(("ratio", "expected"), [(0.25, 25), (1.0, 1)])
def test_load_pilot_config_migrates_only_fractional_percentages(config_path, ratio, expected):
    config_path.write_text(json.dumps({
        "download": {"disk_usage_threshold": 0.75},
        "cleanup": {"elimination_ratio": ratio},
    }), encoding="utf-8")

    config = pilot_config_store.load_pilot_config()

    assert config.download.disk_usage_threshold == 75
    assert config.cleanup.elimination_ratio == expected


def test_missing_pilot_config_uses_defaults(config_path):
    assert pilot_config_store.load_pilot_config() == AutomationConfig()


@pytest.mark.parametrize("contents", [
    "{",
    "[]",
    '{"download": null}',
    '{"cleanup": {"elimination_ratio": 51}}',
])
def test_corrupt_pilot_config_disables_automation(config_path, contents):
    config_path.write_text(contents, encoding="utf-8")

    config = pilot_config_store.load_pilot_config()

    assert config.download.enabled is False
    assert config.cleanup.enabled is False
    assert config_path.read_text(encoding="utf-8") == contents


def test_update_config_replace_failure_keeps_previous_config(config_path, monkeypatch):
    original_config = pilot_routes.pilot_manager.config
    original_engine = pilot_routes.pilot_manager.rule_engine
    pilot_config_store.save_pilot_config(original_config)
    previous_bytes = config_path.read_bytes()
    updated = original_config.model_copy(deep=True)
    updated.download.enabled = not original_config.download.enabled

    def fail_replace(source, destination):
        assert destination == config_path
        assert source.parent == config_path.parent
        assert json.loads(source.read_text(encoding="utf-8")) == updated.model_dump()
        assert destination.read_bytes() == previous_bytes
        raise OSError("simulated replacement failure")

    monkeypatch.setattr(pilot_config_store.os, "replace", fail_replace)

    with pytest.raises(OSError, match="simulated replacement failure"):
        pilot_config_store.save_pilot_config(updated)
    response = TestClient(main.app).post("/api/pilot/config", json=updated.model_dump())

    assert response.status_code == 500
    assert response.json()["detail"] == "Failed to save pilot configuration"
    assert pilot_routes.pilot_manager.config is original_config
    assert pilot_routes.pilot_manager.rule_engine is original_engine
    assert config_path.read_bytes() == previous_bytes
    assert list(config_path.parent.iterdir()) == [config_path]


@pytest.fixture
def auto_delete_path(monkeypatch, tmp_path):
    path = tmp_path / "auto-delete.json"
    monkeypatch.setattr(pilot_config_store, "AUTO_DELETE_PATH", path)
    monkeypatch.setattr(main, "check_rate_limit", lambda _ip: True)
    monkeypatch.setattr(state, "auto_delete_enabled", True)
    return path


def test_auto_delete_toggle_persists_across_startup(auto_delete_path):
    client = TestClient(main.app)
    assert runpy.run_path(state.__file__)["auto_delete_enabled"] is True

    for enabled in (False, False, True):
        response = client.post("/api/auto-delete/toggle", json={"enabled": enabled})

        assert response.status_code == 200
        assert response.json()["enabled"] is enabled
        assert client.get("/api/auto-delete/status").json()["enabled"] is enabled
        assert json.loads(auto_delete_path.read_text(encoding="utf-8")) == {"enabled": enabled}
        assert runpy.run_path(state.__file__)["auto_delete_enabled"] is enabled


def test_auto_delete_toggle_save_failure_keeps_previous_setting(auto_delete_path, monkeypatch):
    pilot_config_store.save_auto_delete_enabled(True)

    def fail_replace(_source, _destination):
        raise OSError("simulated replacement failure")

    monkeypatch.setattr(pilot_config_store.os, "replace", fail_replace)
    client = TestClient(main.app)
    response = client.post("/api/auto-delete/toggle", json={"enabled": False})

    assert response.status_code == 500
    assert response.json()["detail"] == "Failed to save auto-delete setting"
    assert client.get("/api/auto-delete/status").json()["enabled"] is True
    assert pilot_config_store.load_auto_delete_enabled() is True


@pytest.mark.parametrize("contents", ["{", '{"enabled": "true"}'])
def test_corrupt_auto_delete_setting_disables_auto_delete(auto_delete_path, contents):
    auto_delete_path.write_text(contents, encoding="utf-8")

    assert runpy.run_path(state.__file__)["auto_delete_enabled"] is False
