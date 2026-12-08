"""Cached DNS health checks for M-Team hosts."""

import asyncio
import ipaddress
import socket
import time
from datetime import datetime
from urllib.parse import urlsplit

from app.config import BEIJING_TZ, MT_API_HOST, MT_SITE_URL
from app.models import DnsStatus, DnsTargetStatus


DNS_TIMEOUT_SECONDS = 5
DNS_CHECK_INTERVAL_SECONDS = 300
FAKE_IP_RANGE = ipaddress.ip_network("198.18.0.0/15")


def _abnormal_ip(value: str) -> str | None:
    ip = ipaddress.ip_address(value)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if ip in FAKE_IP_RANGE:
        return f"{value} is in the Fake-IP range ({FAKE_IP_RANGE})"
    if (
        not ip.is_global or ip.is_loopback or ip.is_unspecified or ip.is_private
        or ip.is_link_local or ip.is_multicast or ip.is_reserved
    ):
        return f"{value} is not a globally routable unicast IP"
    return None


async def _check_target(host: str) -> DnsTargetStatus:
    started = time.monotonic()
    ips = []
    error = None
    try:
        records = await asyncio.wait_for(
            asyncio.to_thread(socket.getaddrinfo, host, 443, type=socket.SOCK_STREAM),
            timeout=DNS_TIMEOUT_SECONDS,
        )
        ips = list(dict.fromkeys(record[4][0] for record in records))
        abnormal_ips = [reason for ip in ips if (reason := _abnormal_ip(ip))]
        if abnormal_ips:
            error = "; ".join(abnormal_ips)
        elif not ips:
            error = "DNS lookup returned no IP addresses"
    except TimeoutError:
        error = f"DNS lookup timed out after {DNS_TIMEOUT_SECONDS:g}s"
    except (OSError, ValueError) as exc:
        error = f"DNS lookup failed: {exc}"
    return DnsTargetStatus(
        host=host,
        status="error" if error else "ok",
        ips=ips,
        latency_ms=round((time.monotonic() - started) * 1000, 1),
        error=error,
    )


def _extract_host(url: str) -> str | None:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    host = parsed.hostname.rstrip(".").lower()
    return host or None


class DnsHealth:
    def __init__(self) -> None:
        self.snapshot = DnsStatus()

    async def check(self) -> DnsStatus:
        hosts: list[str] = []
        config_errors: list[DnsTargetStatus] = []

        api_host = (MT_API_HOST or "").strip().rstrip(".").lower()
        if api_host:
            hosts.append(api_host)
        else:
            config_errors.append(
                DnsTargetStatus(
                    host="MT_API_HOST",
                    status="error",
                    ips=[],
                    latency_ms=0.0,
                    error="Invalid MT_API_HOST configuration",
                )
            )

        site_raw = (MT_SITE_URL or "").strip()
        if site_raw:
            site_host = _extract_host(site_raw)
            if site_host:
                if site_host not in hosts:
                    hosts.append(site_host)
            else:
                config_errors.append(
                    DnsTargetStatus(
                        host=site_raw,
                        status="error",
                        ips=[],
                        latency_ms=0.0,
                        error="Invalid MT_SITE_URL configuration",
                    )
                )

        probed = list(await asyncio.gather(*(_check_target(host) for host in hosts))) if hosts else []
        targets = probed + config_errors
        failures = [target.host for target in targets if target.status == "error"]
        status = "ok"
        if failures:
            status = "error" if len(failures) == len(targets) else "degraded"
        self.snapshot = DnsStatus(
            status=status,
            checked_at=datetime.now(BEIJING_TZ).isoformat(),
            targets=targets,
            error=f"DNS checks failed for {', '.join(failures)}" if failures else None,
        )
        return self.snapshot

    async def run(self) -> None:
        while True:
            await self.check()
            await asyncio.sleep(DNS_CHECK_INTERVAL_SECONDS)


dns_health = DnsHealth()
