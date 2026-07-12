import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routes import home


class FakeUpstreamResponse:
    def __init__(self, status_code, content=b"", headers=None, chunks=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.chunks = chunks
        self.iterated = False

    async def aiter_bytes(self):
        self.iterated = True
        for chunk in self.chunks if self.chunks is not None else [self.content]:
            yield chunk


class FakeStream:
    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc

    async def __aenter__(self):
        if self.exc is not None:
            raise self.exc
        return self.result

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class FakeHttpClient:
    def __init__(self, result=None, exc=None):
        self.result = result
        self.exc = exc
        self.calls = []
        self.methods = []

    def stream(self, method, url, **kwargs):
        self.methods.append(method)
        self.calls.append((url, kwargs))
        return FakeStream(self.result, self.exc)


def make_client(monkeypatch, fake_http=None):
    if fake_http is not None:
        async def fake_get_http_client():
            return fake_http

        monkeypatch.setattr(home, "get_http_client", fake_get_http_client)

    app = FastAPI()
    app.include_router(home.router)
    return TestClient(app)

def stub_resolved_ips(monkeypatch, ips):
    calls = []

    def fake_resolve_host_ips(hostname):
        calls.append(hostname)
        return list(ips)

    monkeypatch.setattr(home, "_resolve_host_ips", fake_resolve_host_ips, raising=False)
    return calls


def stub_resolver_failure(monkeypatch, exc):
    def fake_resolve_host_ips(hostname):
        raise exc

    monkeypatch.setattr(home, "_resolve_host_ips", fake_resolve_host_ips)


def test_home_poster_rejects_non_allowlisted_host(monkeypatch):
    client = make_client(monkeypatch)

    response = client.get("/api/home/poster", params={"u": "https://example.com/x.jpg"})

    assert response.status_code == 400


def test_home_poster_fetches_douban_with_referer_and_returns_image(monkeypatch):
    fake_http = FakeHttpClient(
        FakeUpstreamResponse(200, b"webp-bytes", {"content-type": "image/webp"})
    )
    resolver_calls = stub_resolved_ips(monkeypatch, ["1.2.3.4"])
    client = make_client(monkeypatch, fake_http)
    url = "https://img9.doubanio.com/view/photo/l/public/p123456.webp"

    response = client.get("/api/home/poster", params={"u": url})

    assert response.status_code == 200
    assert response.content == b"webp-bytes"
    assert response.headers["content-type"] == "image/webp"
    assert response.headers["cache-control"] == "public, max-age=86400"
    assert resolver_calls == ["img9.doubanio.com"]
    assert fake_http.calls[0][0] == url
    assert fake_http.methods == ["GET"]
    request_kwargs = fake_http.calls[0][1]
    assert request_kwargs["follow_redirects"] is False
    assert request_kwargs["headers"]["Referer"] == "https://movie.douban.com/"
    assert request_kwargs["headers"]["User-Agent"]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"content-type": "text/html; charset=utf-8"},
        {"content-type": "image/svg+xml"},
    ],
)
def test_home_poster_returns_502_for_non_image_content_type(monkeypatch, headers):
    fake_http = FakeHttpClient(FakeUpstreamResponse(200, b"<html>", headers))
    stub_resolved_ips(monkeypatch, ["1.2.3.4"])
    client = make_client(monkeypatch, fake_http)

    response = client.get(
        "/api/home/poster",
        params={"u": "https://image.tmdb.org/t/p/w500/not-an-image.jpg"},
    )

    assert response.status_code == 502
    assert len(fake_http.calls) == 1


def test_home_poster_returns_502_for_redirect_response(monkeypatch):
    fake_http = FakeHttpClient(
        FakeUpstreamResponse(
            302,
            b"",
            {"location": "http://169.254.169.254/latest/meta-data/"},
        )
    )
    resolver_calls = stub_resolved_ips(monkeypatch, ["1.2.3.4"])
    client = make_client(monkeypatch, fake_http)
    url = "https://img9.doubanio.com/view/photo/l/public/p123456.webp"

    response = client.get("/api/home/poster", params={"u": url})

    assert response.status_code == 502
    assert resolver_calls == ["img9.doubanio.com"]
    assert fake_http.calls[0][1]["follow_redirects"] is False


@pytest.mark.parametrize(
    "resolved_ip",
    [
        "127.0.0.1",
        "::1",
        "169.254.169.254",
        "10.0.0.5",
        "192.168.1.10",
        "172.16.0.1",
        "100.64.0.1",
        "fd00::1",
    ],
)
def test_home_poster_rejects_allowlisted_host_resolving_to_blocked_ip(
    monkeypatch, resolved_ip
):
    fake_http = FakeHttpClient(FakeUpstreamResponse(200, b"image"))
    resolver_calls = stub_resolved_ips(monkeypatch, [resolved_ip])
    client = make_client(monkeypatch, fake_http)

    response = client.get(
        "/api/home/poster",
        params={"u": "https://image.tmdb.org/t/p/w500/private.jpg"},
    )

    assert response.status_code == 400
    assert resolver_calls == ["image.tmdb.org"]
    assert fake_http.calls == []


def test_home_poster_allows_surge_clash_fake_ip_dns_range(monkeypatch):
    fake_http = FakeHttpClient(
        FakeUpstreamResponse(200, b"fake-ip-image", {"content-type": "image/jpeg"})
    )
    # Surge/Clash enhanced-mode fake-IP DNS uses 198.18.0.0/15; this sentinel must pass.
    resolver_calls = stub_resolved_ips(monkeypatch, ["198.18.64.91"])
    client = make_client(monkeypatch, fake_http)

    response = client.get(
        "/api/home/poster",
        params={"u": "https://image.tmdb.org/t/p/w500/fake-ip.jpg"},
    )

    assert response.status_code == 200
    assert response.content == b"fake-ip-image"
    assert resolver_calls == ["image.tmdb.org"]


def test_home_poster_returns_502_when_resolution_fails(monkeypatch):
    fake_http = FakeHttpClient(FakeUpstreamResponse(200, b"image"))
    stub_resolver_failure(monkeypatch, OSError("dns unavailable"))
    client = make_client(monkeypatch, fake_http)

    response = client.get(
        "/api/home/poster",
        params={"u": "https://image.tmdb.org/t/p/w500/dns.jpg"},
    )

    assert response.status_code == 502
    assert fake_http.calls == []


def test_home_poster_returns_502_when_resolution_returns_no_addresses(monkeypatch):
    fake_http = FakeHttpClient(FakeUpstreamResponse(200, b"image"))
    resolver_calls = stub_resolved_ips(monkeypatch, [])
    client = make_client(monkeypatch, fake_http)

    response = client.get(
        "/api/home/poster",
        params={"u": "https://image.tmdb.org/t/p/w500/dns.jpg"},
    )

    assert response.status_code == 502
    assert resolver_calls == ["image.tmdb.org"]
    assert fake_http.calls == []


def test_home_poster_returns_502_for_upstream_non_success(monkeypatch):
    fake_http = FakeHttpClient(FakeUpstreamResponse(404, b"missing"))
    stub_resolved_ips(monkeypatch, ["1.2.3.4"])
    client = make_client(monkeypatch, fake_http)

    response = client.get(
        "/api/home/poster",
        params={"u": "https://image.tmdb.org/t/p/w500/missing.jpg"},
    )

    assert response.status_code == 502


def test_home_poster_returns_502_for_upstream_exception(monkeypatch):
    fake_http = FakeHttpClient(exc=TimeoutError("slow"))
    stub_resolved_ips(monkeypatch, ["1.2.3.4"])
    client = make_client(monkeypatch, fake_http)

    response = client.get(
        "/api/home/poster",
        params={"u": "https://image.tmdb.org/t/p/w500/missing.jpg"},
    )

    assert response.status_code == 502


def test_home_poster_rejects_declared_oversized_image_without_reading_body(
    monkeypatch,
):
    upstream = FakeUpstreamResponse(
        200,
        b"not-read",
        {
            "content-type": "image/jpeg",
            "content-length": str(home.POSTER_MAX_BYTES + 1),
        },
    )
    fake_http = FakeHttpClient(upstream)
    stub_resolved_ips(monkeypatch, ["1.2.3.4"])
    client = make_client(monkeypatch, fake_http)

    response = client.get(
        "/api/home/poster",
        params={"u": "https://image.tmdb.org/t/p/w500/too-large.jpg"},
    )

    assert response.status_code == 502
    assert upstream.iterated is False


def test_home_poster_rejects_stream_that_exceeds_size_limit(monkeypatch):
    monkeypatch.setattr(home, "POSTER_MAX_BYTES", 4)
    upstream = FakeUpstreamResponse(
        200,
        headers={"content-type": "image/jpeg"},
        chunks=[b"123", b"45"],
    )
    fake_http = FakeHttpClient(upstream)
    stub_resolved_ips(monkeypatch, ["1.2.3.4"])
    client = make_client(monkeypatch, fake_http)

    response = client.get(
        "/api/home/poster",
        params={"u": "https://image.tmdb.org/t/p/w500/too-large.jpg"},
    )

    assert response.status_code == 502
    assert upstream.iterated is True


def test_home_media_wall_projects_internal_sources_before_proxying(monkeypatch):
    class MustNotBeCopied:
        def __deepcopy__(self, memo):
            raise AssertionError("raw sources must be projected out before proxying")

    monkeypatch.setattr(
        home.media_wall_service,
        "get_snapshot",
        lambda: {"rails": [], "sources": {"latest": MustNotBeCopied()}},
    )
    client = make_client(monkeypatch)

    response = client.get("/api/home/media-wall")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, max-age=60"
    assert "sources" not in response.json()
