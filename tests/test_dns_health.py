import asyncio
import json
import socket
import threading
from datetime import datetime, timedelta

import pytest

from app.services import dns_health


def _records(*ips):
    return [(None, None, None, None, (ip, 443)) for ip in ips]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "site_url,api_ips,site_ips,expected",
    [
        ("https://API.M-TEAM.IO./detail", ["104.26.0.10", "104.26.0.10"], [], "ok"),
        ("https://kp.m-team.cc/detail", ["104.26.0.10"], ["2606:4700::1"], "ok"),
        ("https://kp.m-team.cc", ["104.26.0.10"], ["104.26.0.11", "198.19.1.2"], "degraded"),
        ("https://kp.m-team.cc", ["127.0.0.1"], [], "error"),
    ],
)
async def test_dns_snapshot(monkeypatch, site_url, api_ips, site_ips, expected):
    main_thread = threading.get_ident()
    hosts = []

    def getaddrinfo(host, port, *, type):
        assert threading.get_ident() != main_thread
        assert port == 443 and type == socket.SOCK_STREAM
        hosts.append(host)
        ips = api_ips if host == "api.m-team.io" else site_ips
        if not ips:
            raise socket.gaierror("unresolved")
        return _records(*ips)

    monkeypatch.setattr(dns_health, "MT_SITE_URL", site_url)
    monkeypatch.setattr(dns_health.socket, "getaddrinfo", getaddrinfo)
    health = dns_health.DnsHealth()
    assert health.snapshot.model_dump() == {
        "status": "unknown", "checked_at": None, "targets": [], "error": None,
    }
    result = await health.check()
    assert result is health.snapshot
    assert result.status == expected
    assert datetime.fromisoformat(result.checked_at).utcoffset() == timedelta(hours=8)
    expected_hosts = ["api.m-team.io"] if "API.M-TEAM.IO." in site_url else ["api.m-team.io", "kp.m-team.cc"]
    assert [target.host for target in result.targets] == expected_hosts
    assert sorted(hosts) == sorted(expected_hosts)
    assert result.targets[0].ips == list(dict.fromkeys(api_ips))
    assert all(target.latency_ms >= 0 for target in result.targets)
    if expected == "degraded":
        assert result.targets[1].status == "error"
        assert "Fake-IP" in result.targets[1].error
        assert "198.19.1.2" in result.targets[1].error
    if expected == "error":
        assert all(target.status == "error" for target in result.targets)
        assert "127.0.0.1" in result.targets[0].error
        assert "unresolved" in result.targets[1].error
    assert (result.error is None) == (expected == "ok")


@pytest.mark.asyncio
async def test_dns_timeout(monkeypatch):
    async def stalled_lookup(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(dns_health.asyncio, "to_thread", stalled_lookup)
    monkeypatch.setattr(dns_health, "DNS_TIMEOUT_SECONDS", 0.01)
    result = await dns_health._check_target("api.m-team.cc")

    assert result.status == "error"
    assert result.ips == []
    assert "timed out" in result.error


@pytest.mark.parametrize("ip", ["0.0.0.0", "192.168.1.1", "169.254.1.1", "::1", "100.64.0.1", "224.0.0.1"])
def test_dns_rejects_non_global_or_non_unicast_addresses(ip):
    assert ip in dns_health._abnormal_ip(ip)


@pytest.mark.asyncio
async def test_runtime_status_reads_cached_dns_without_probing(monkeypatch):
    from app import main

    health = dns_health.DnsHealth()
    monkeypatch.setattr(main, "dns_health", health)

    response = await main.api_status()
    assert json.loads(response.body)["dns"] == health.snapshot.model_dump()
    assert "dns" not in await main.health_check()


@pytest.mark.asyncio
async def test_dns_reports_malformed_site_url_as_error(monkeypatch):
    def getaddrinfo(host, port, *, type):
        return _records("104.26.0.10")

    monkeypatch.setattr(dns_health, "MT_SITE_URL", "kp.m-team.cc")
    monkeypatch.setattr(dns_health.socket, "getaddrinfo", getaddrinfo)
    health = dns_health.DnsHealth()
    result = await health.check()

    assert result.status == "degraded"
    assert [t.host for t in result.targets] == ["api.m-team.io", "kp.m-team.cc"]
    assert result.targets[1].status == "error"
    assert "Invalid MT_SITE_URL" in result.targets[1].error
