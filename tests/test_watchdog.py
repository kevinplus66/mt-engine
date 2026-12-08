from urllib.parse import parse_qs

import httpx
import pytest

from app.services import qbittorrent, qbittorrent_session
from app.watchdog import Watchdog


HEALTH_URL = "http://mt-engine:5050/health"
QB_URL = "http://qb.local:8080"


def _torrent(index, tags, state="downloading", progress=0.5):
    return {"hash": f"{index:040x}", "tags": tags, "state": state, "progress": progress}


@pytest.fixture
def clients(monkeypatch):
    client_class = httpx.AsyncClient
    for module in (qbittorrent, qbittorrent_session):
        monkeypatch.setattr(module, "QBITTORRENT_URL", QB_URL)
    monkeypatch.setattr(qbittorrent_session, "QBITTORRENT_USER", "watchdog")
    monkeypatch.setattr(qbittorrent_session, "QBITTORRENT_PASSWORD", "test-password")
    monkeypatch.setattr(qbittorrent_session, "_qb_session_lock", None)
    qbittorrent_session.qb_clear_session()

    def connect(handler):
        def client(**kwargs):
            return client_class(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", client)
        return client()

    yield connect
    qbittorrent_session.qb_clear_session()


def _login(request):
    assert parse_qs(request.content.decode()) == {"username": ["watchdog"], "password": ["test-password"]}
    return httpx.Response(200, text="Ok.", headers={"set-cookie": "QBT_SID_test=test-sid; Path=/"})


@pytest.mark.asyncio
async def test_healthy_probe_resets_transient_failures(clients):
    responses = iter([
        httpx.Response(503),
        httpx.Response(503),
        httpx.Response(200, json={"status": "ok"}),
        httpx.Response(503),
        httpx.Response(503),
        httpx.Response(200, json={"status": "ok"}),
    ])

    def handle(request):
        assert str(request.url) == HEALTH_URL
        return next(responses)

    watchdog = Watchdog(HEALTH_URL, failure_threshold=3, timeout=10)
    async with clients(handle) as client:
        for expected in (1, 2, 0, 1, 2, 0):
            await watchdog.tick(client)
            assert watchdog.failures == expected


@pytest.mark.asyncio
async def test_bad_health_payload_counts_as_failure_until_valid_ok(clients):
    torrent = _torrent(1, "PILOT")
    stopped = []
    health_responses = iter([
        httpx.Response(503),
        httpx.Response(200, json={"status": "error"}),
        httpx.Response(200, text="<html>error</html>"),
        httpx.Response(200, text=""),
        httpx.Response(200, json={"status": "ok"}),
    ])

    def handle(request):
        if str(request.url) == HEALTH_URL:
            return next(health_responses)
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "login":
            return _login(request)
        if endpoint == "info":
            return httpx.Response(200, json=[torrent])
        assert endpoint == "stop"
        hashes = parse_qs(request.content.decode())["hashes"][0].split("|")
        stopped.append(hashes)
        torrent["state"] = "stoppedDL"
        return httpx.Response(200)

    watchdog = Watchdog(HEALTH_URL, failure_threshold=3, timeout=10)
    async with clients(handle) as client:
        await watchdog.tick(client)
        assert watchdog.failures == 1
        assert not stopped

        await watchdog.tick(client)
        assert watchdog.failures == 2
        assert not stopped

        # Third probe returns non-JSON 200 HTML -> trips outage and pauses
        await watchdog.tick(client)
        assert watchdog.failures == 3
        assert stopped == [[torrent["hash"]]]

        # Empty 200 body does NOT reset failures
        await watchdog.tick(client)
        assert watchdog.failures == 3

        # Valid {"status": "ok"} resets failures
        await watchdog.tick(client)
        assert watchdog.failures == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("qb_major", "expected_endpoints"), [(4, ["stop", "pause"]), (5, ["stop"])])
async def test_outage_only_pauses_active_incomplete_managed_downloads(clients, caplog, qb_major, expected_endpoints):
    pilot = _torrent(1, "PILOT, MTID:100")
    sonar = _torrent(2, "声呐做种", "queuedDL")
    newly_active = _torrent(3, "PILOT", "pausedDL")
    finished_during_check = _torrent(4, "PILOT")
    tasks = [
        pilot, sonar, newly_active, finished_during_check,
        _torrent(5, "PILOT", "uploading", 1),
        _torrent(6, "声呐做种", "downloading", 1),
        _torrent(7, "PILOT", "uploading", 0.9),
        _torrent(8, "雷达下载, PILOT"),
        _torrent(9, "RADAR, 声呐做种"),
        _torrent(16, "PILOT, radar"),
        _torrent(10, "保种魔力"),
        _torrent(11, "PILOTING"),
        _torrent(12, "PILOT", "stoppedDL"),
        _torrent(13, "PILOT", progress=None),
        _torrent(14, "PILOT", progress=True),
        _torrent(15, "保种魔力, PILOT"),
        _torrent(17, "PILOT, 考核下载"),
    ]
    healthy = False
    list_calls = 0
    mutations = []

    def handle(request):
        nonlocal list_calls
        if str(request.url) == HEALTH_URL:
            if not healthy:
                raise httpx.ConnectError("mt-engine unavailable", request=request)
            return httpx.Response(200, json={"status": "ok"})
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "login":
            return _login(request)
        assert request.headers["cookie"] == "QBT_SID_test=test-sid"
        if endpoint == "info":
            list_calls += 1
            if list_calls == 2:
                finished_during_check.update(progress=1, state="uploading")
            return httpx.Response(200, json=tasks)

        assert endpoint in {"stop", "pause"}
        hashes = parse_qs(request.content.decode())["hashes"][0].split("|")
        mutations.append((endpoint, hashes))
        if endpoint == "stop" and qb_major == 4:
            return httpx.Response(404)
        for task in tasks:
            if task["hash"] in hashes:
                task["state"] = "pausedDL" if qb_major == 4 else "stoppedDL"
        return httpx.Response(200)

    watchdog = Watchdog(HEALTH_URL, failure_threshold=3, timeout=10)
    async with clients(handle) as client:
        await watchdog.tick(client)
        await watchdog.tick(client)
        assert list_calls == 0
        await watchdog.tick(client)
        expected = [(endpoint, [pilot["hash"], sonar["hash"]]) for endpoint in expected_endpoints]
        assert mutations == expected

        await watchdog.tick(client)
        assert mutations == expected

        newly_active["state"] = "downloading"
        await watchdog.tick(client)
        expected.extend((endpoint, [newly_active["hash"]]) for endpoint in expected_endpoints)
        assert mutations == expected

        healthy = True
        with caplog.at_level("INFO"):
            await watchdog.tick(client)
        assert "mt-engine recovery" in caplog.text
        assert watchdog.failures == 0
        assert mutations == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("first_failure", ["login", "info", "stop"])
async def test_watchdog_retries_after_qbittorrent_failure(clients, first_failure):
    fail = True
    stopped = []
    torrent = _torrent(1, "PILOT")

    def handle(request):
        if str(request.url) == HEALTH_URL:
            return httpx.Response(503)
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if fail and endpoint == first_failure:
            if endpoint == "login":
                return httpx.Response(200, text="Fails.")
            return httpx.Response(503)
        if endpoint == "login":
            return _login(request)
        if endpoint == "info":
            return httpx.Response(200, json=[torrent])
        assert endpoint == "stop"
        stopped.append(parse_qs(request.content.decode())["hashes"][0])
        return httpx.Response(200)

    watchdog = Watchdog(HEALTH_URL, failure_threshold=1, timeout=10)
    async with clients(handle) as client:
        await watchdog.tick(client)
        assert not stopped
        fail = False
        await watchdog.tick(client)
        assert stopped == [torrent["hash"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_mode", ["403_relogin", "qb4_fallback"])
async def test_watchdog_reapplies_eligibility_before_mutation_retry(clients, retry_mode):
    stays_eligible = _torrent(1, "PILOT")
    changes_on_retry = _torrent(2, "PILOT")
    tasks = [stays_eligible, changes_on_retry]
    mutations = []
    login_count = 0

    def handle(request):
        nonlocal login_count
        if str(request.url) == HEALTH_URL:
            return httpx.Response(503)
        endpoint = request.url.path.rsplit("/", 1)[-1]
        if endpoint == "login":
            login_count += 1
            return httpx.Response(
                200,
                text="Ok.",
                headers={"set-cookie": f"QBT_SID_test=sid-{login_count}; Path=/"},
            )
        if endpoint == "info":
            return httpx.Response(200, json=tasks)

        assert endpoint in {"stop", "pause"}
        hashes = parse_qs(request.content.decode())["hashes"][0].split("|")
        mutations.append((endpoint, request.headers["cookie"], hashes))

        if len(mutations) == 1:
            if retry_mode == "403_relogin":
                changes_on_retry.update(progress=1, state="uploading")
                return httpx.Response(403)
            changes_on_retry["tags"] = "PILOT, radar"
            return httpx.Response(404)

        return httpx.Response(200)

    watchdog = Watchdog(HEALTH_URL, failure_threshold=1, timeout=10)
    async with clients(handle) as client:
        await watchdog.tick(client)

    assert len(mutations) == 2
    assert mutations[0][2] == [stays_eligible["hash"], changes_on_retry["hash"]]
    if retry_mode == "403_relogin":
        assert mutations[1] == ("stop", "QBT_SID_test=sid-2", [stays_eligible["hash"]])
    else:
        assert mutations[1] == ("pause", "QBT_SID_test=sid-1", [stays_eligible["hash"]])
