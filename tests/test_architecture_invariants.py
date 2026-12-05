"""Executable architecture, config, and safety invariants.

Replaces unstructured prose rules with deterministic CI-enforced checks.
"""

import ast
import json
import re
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.config as config
import app.core.pilot as pilot_core
import app.core.rules as pilot_rules
import app.main as main
import app.services.http_client as http_client_module
import app.services.mteam_api as mteam_api_module
from app.models import AutomationConfig

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
ROUTES_DIR = APP_DIR / "routes"

_MTEAM_CONFIG_SYMBOLS = frozenset(
    {
        "MT_API_BASE",
        "MT_SEARCH_URL",
        "MT_CATEGORY_URL",
        "MT_USER_TORRENT_URL",
        "MT_PROFILE_URL",
    }
)
_ROUTE_HTTP_CLIENT_ALLOWLIST = frozenset({"home.py"})
_SECRET_PATTERNS = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"https?://(?:192\.168\.|10\.|172\.(?:1[6-9]|2\d|3[01])\.)\d+"),
)
_STALE_AUTH_TERMS = ("require" + "_api_key", "MT_ENGINE_" + "API_KEY")


def _python_files(directory: Path) -> list[Path]:
    return sorted(
        path
        for path in directory.rglob("*.py")
        if "__pycache__" not in path.parts
    )


def _imported_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module:
                names.add(module)
            for alias in node.names:
                names.add(f"{module}.{alias.name}" if module else alias.name)
                names.add(alias.name)
    return names


def test_mteam_api_access_goes_through_shared_client():
    allowed = {
        (APP_DIR / "config.py").resolve(),
        (APP_DIR / "services" / "mteam_api.py").resolve(),
    }
    violations: list[str] = []

    for path in _python_files(APP_DIR):
        if path.resolve() in allowed:
            continue
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        imported = _imported_names(tree)
        leaked_symbols = sorted(_MTEAM_CONFIG_SYMBOLS & imported)
        if leaked_symbols:
            violations.append(
                f"{path.relative_to(ROOT)} imports M-Team URL constant(s): {', '.join(leaked_symbols)}"
            )
        if "api.m-team.io" in source:
            violations.append(
                f"{path.relative_to(ROOT)} hardcodes api.m-team.io instead of using mt_client"
            )

    assert not violations, "\n".join(violations)


def test_route_modules_respect_service_boundaries():
    violations: list[str] = []

    for path in _python_files(ROUTES_DIR):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imported = _imported_names(tree)
        for forbidden in ("sqlite3", "httpx"):
            if forbidden in imported:
                violations.append(
                    f"{path.relative_to(ROOT)} imports {forbidden} directly; move storage/HTTP into app/services/"
                )
        if (
            "app.services.http_client" in imported
            and path.name not in _ROUTE_HTTP_CLIENT_ALLOWLIST
        ):
            violations.append(
                f"{path.relative_to(ROOT)} imports app.services.http_client directly"
            )

    assert not violations, "\n".join(violations)


def test_sqlite_services_do_not_branch_on_fragile_no_such_table_text():
    violations: list[str] = []
    for path in _python_files(APP_DIR / "services"):
        text = path.read_text(encoding="utf-8")
        if "no such table" in text.lower():
            violations.append(
                f"{path.relative_to(ROOT)} matches 'no such table' error text; query sqlite_master/sqlite_schema instead"
            )
    assert not violations, "\n".join(violations)


def test_home_media_wall_endpoint_is_read_only_without_network_calls(monkeypatch):
    async def forbid_http(*_args, **_kwargs):
        raise AssertionError("GET /api/home/media-wall must not perform outbound HTTP calls")

    async def forbid_mteam(*_args, **_kwargs):
        raise AssertionError("GET /api/home/media-wall must not trigger M-Team requests")

    monkeypatch.setattr(http_client_module, "get_http_client", forbid_http)
    monkeypatch.setattr(mteam_api_module.mt_client, "_request", forbid_mteam)
    monkeypatch.setattr(
        main.media_wall_service,
        "get_snapshot",
        lambda: {
            "version": 1,
            "updated_at": "2026-06-14T12:00:00+08:00",
            "next_refresh": "2026-06-14T18:00:00+08:00",
            "stale": False,
            "error": None,
            "rails": [],
        },
    )

    client = TestClient(main.app)
    response = client.get("/api/home/media-wall")

    assert response.status_code == 200
    assert response.json()["rails"] == []


def test_version_is_in_sync_across_changelog_frontend_and_readmes():
    version = config.__version__
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), f"Invalid version: {version}"

    pkg = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert pkg["version"] == version

    readme_en = (ROOT / "README.md").read_text(encoding="utf-8")
    readme_zh = (ROOT / "README.zh-CN.md").read_text(encoding="utf-8")
    assert f"version-{version}-" in readme_en
    assert f"version-{version}-" in readme_zh


def test_config_env_vars_are_documented_in_env_example_without_dead_keys():
    env_example_text = (ROOT / ".env.example").read_text(encoding="utf-8")
    env_example_keys = {
        match.group(1)
        for line in env_example_text.splitlines()
        if (match := re.match(r"^([A-Z0-9_]+)=", line))
    }

    config_text = (APP_DIR / "config.py").read_text(encoding="utf-8")
    config_keys = set(re.findall(r'os\.getenv\(\s*"([A-Z0-9_]+)"', config_text))

    missing_from_example = sorted(config_keys - env_example_keys)
    assert not missing_from_example, (
        f"app/config.py reads env vars missing from .env.example: {missing_from_example}"
    )

    reference_corpus = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in [
            *_python_files(APP_DIR),
            ROOT / "docker-compose.yml",
            ROOT / "Dockerfile",
            *(ROOT / "scripts").glob("*"),
        ]
        if path.is_file()
    )
    dead_keys = sorted(key for key in env_example_keys if key not in reference_corpus)
    assert not dead_keys, (
        f".env.example documents keys not referenced in app/, docker-compose.yml, Dockerfile, or scripts/: {dead_keys}"
    )


def test_gitignore_protects_runtime_data_and_env_secrets():
    gitignore_lines = {
        line.strip()
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    required_entries = {
        ".env",
        ".env.local",
        "data/panel.db",
        "data/mt_engine.db",
        "data/pilot.json",
        "data/pilot_stats.json",
        "data/pilot_history.db",
        "data/media_wall_snapshot.json",
        "data/media_metadata_cache.json",
    }
    missing = sorted(required_entries - gitignore_lines)
    assert not missing, f".gitignore missing required protection entries: {missing}"


def test_tracked_files_contain_no_secrets_private_lan_urls_or_stale_api_key_docs():
    tracked = subprocess.check_output(
        ["git", "ls-files"], cwd=ROOT, text=True
    ).splitlines()
    ignored_proc = subprocess.run(
        ["git", "check-ignore", "--no-index", "--stdin"],
        input="\n".join(tracked) + "\n",
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    ignored = set(ignored_proc.stdout.splitlines())
    violations: list[str] = []

    for rel in tracked:
        if rel in ignored:
            continue
        if rel.endswith((".ico", ".png", ".jpg", ".webp", ".woff2", "package-lock.json")):
            continue
        path = ROOT / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for pattern in _SECRET_PATTERNS:
            if pattern.search(text):
                violations.append(f"{rel} matched forbidden secret/LAN pattern {pattern.pattern}")
        if rel.endswith((".md", ".example", ".yml", ".yaml")):
            for term in _STALE_AUTH_TERMS:
                if term in text:
                    violations.append(f"{rel} references removed auth term {term}")

    assert not violations, "\n".join(violations)


@pytest.mark.asyncio
async def test_pilot_download_cycle_subtracts_newly_queued_tasks_from_disk_budget(monkeypatch):
    async def _async_value(value):
        return value

    cfg = AutomationConfig()
    cfg.download.enabled = True
    cfg.download.max_active_tasks = 5
    cfg.download.rules.min_size_gb = 1
    cfg.download.rules.max_size_gb = 50
    cfg.download.rules.min_leechers = 1
    cfg.download.rules.max_seeders = 10
    manager = pilot_core.PilotManager()
    manager.config = cfg
    manager.rule_engine = pilot_rules.RuleEngine(cfg)

    gib = 1024**3
    torrents = [
        {
            "id": "fit-first",
            "name": "First 6GiB Torrent",
            "size": 6 * gib,
            "discount": "FREE",
            "discount_end_time": None,
            "remaining": {"hours": 24},
            "seeders": 1,
            "leechers": 50,
        },
        {
            "id": "overflow-second",
            "name": "Second 6GiB Torrent",
            "size": 6 * gib,
            "discount": "FREE",
            "discount_end_time": None,
            "remaining": {"hours": 24},
            "seeders": 1,
            "leechers": 25,
        },
    ]

    monkeypatch.setattr(
        pilot_core.state,
        "cached_data",
        {"torrents": torrents, "error": None, "last_update": "fresh"},
    )
    monkeypatch.setattr(pilot_core, "check_disk_space", lambda _config: True)
    monkeypatch.setattr(
        pilot_core,
        "ensure_download_cache_fresh",
        lambda _config, **_kwargs: _async_value(True),
    )
    monkeypatch.setattr(pilot_core, "qb_login", lambda: _async_value("sid"))
    monkeypatch.setattr(manager, "_get_existing_mteam_ids", lambda _sid: _async_value(set()))
    monkeypatch.setattr(pilot_core, "qb_get_torrents", lambda _sid: _async_value([]))
    monkeypatch.setattr(manager, "_get_download_capacity_budget_bytes", lambda _tasks: 10 * gib)

    downloaded: list[str] = []

    async def fake_download(torrent_arg, _sid, _score):
        downloaded.append(torrent_arg["id"])
        return True

    monkeypatch.setattr(manager, "_download_torrent", fake_download)

    await manager.run_download_cycle(force=True)

    assert downloaded == ["fit-first"]
