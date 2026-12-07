from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any, Optional

import pytest

from app.services import mteam_api
from app.services.mteam_api import MTClient
from app.services.runtime_status import runtime_status


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        payload: Any = None,
        json_error: Optional[Exception] = None,
        headers: Optional[dict] = None,
    ):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error
        self.headers = headers or {}

    def json(self):
        if self._json_error is not None:
            raise self._json_error
        return self._payload


class _FakeHTTPClient:
    def __init__(self, response):
        self._response = response

    async def post(self, url, **kwargs):
        return self._response


@pytest.fixture(autouse=True)
def reset_runtime_status():
    runtime_status.reset()
    yield
    runtime_status.reset()


def _patch_client(monkeypatch, response):
    async def fake_get_http_client():
        return _FakeHTTPClient(response)

    monkeypatch.setattr(mteam_api, "get_http_client", fake_get_http_client)
    monkeypatch.setattr(mteam_api, "MT_TOKEN", "token")


async def _search_adult_page_one(client):
    return await client._search_free_torrents_page(
        "FREE",
        mode="adult",
        page=1,
        page_size=100,
        sort_field=None,
        sort_direction=None,
    )


@pytest.mark.asyncio
async def test_http_error_status_is_propagated_into_shard_error(monkeypatch):
    _patch_client(
        monkeypatch,
        _FakeResponse(status_code=503, json_error=ValueError("not json")),
    )
    client = MTClient(request_delay=0)

    result = await _search_adult_page_one(client)

    assert result.succeeded is False
    assert "HTTP 503" in result.error
    assert result.http_status == 503
    assert runtime_status.mteam.ok is False
    assert "HTTP 503" in str(runtime_status.mteam.last_error)


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after", [None, "900", "invalid", "http-date"])
async def test_http_429_propagates_structured_status_and_retry_after(monkeypatch, retry_after):
    expected_delay = None
    if retry_after == "http-date":
        retry_after = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=900))
        expected_delay = pytest.approx(900, abs=2)
    elif retry_after == "900":
        expected_delay = 900
    _patch_client(
        monkeypatch,
        _FakeResponse(
            status_code=429,
            json_error=ValueError("not json"),
            headers={"Retry-After": retry_after} if retry_after else {},
        ),
    )
    client = MTClient(request_delay=0)

    for result in (
        await _search_adult_page_one(client),
        await client.search_free_torrents_with_status(mode="adult"),
    ):
        assert result.succeeded is False
        assert result.http_status == 429
        assert result.retry_after_seconds == expected_delay
        assert "HTTP 429" in result.error
    assert runtime_status.mteam.last_error == "HTTP 429"


@pytest.mark.asyncio
async def test_business_error_message_is_propagated_into_shard_error(monkeypatch):
    _patch_client(
        monkeypatch,
        _FakeResponse(payload={"code": "1", "message": "rate limit exceeded", "data": None}),
    )
    client = MTClient(request_delay=0)

    result = await _search_adult_page_one(client)

    assert result.succeeded is False
    assert "rate limit exceeded" in result.error


@pytest.mark.asyncio
async def test_non_json_200_response_is_labeled_as_non_json(monkeypatch):
    _patch_client(
        monkeypatch,
        _FakeResponse(status_code=200, json_error=ValueError("invalid body")),
    )
    client = MTClient(request_delay=0)

    result = await _search_adult_page_one(client)

    assert result.succeeded is False
    assert "响应非 JSON" in result.error


@pytest.mark.asyncio
async def test_network_exception_is_propagated_into_shard_error(monkeypatch):
    class _RaisingHTTPClient:
        async def post(self, url, **kwargs):
            raise TimeoutError("read timed out")

    async def fake_get_http_client():
        return _RaisingHTTPClient()

    monkeypatch.setattr(mteam_api, "get_http_client", fake_get_http_client)
    monkeypatch.setattr(mteam_api, "MT_TOKEN", "token")
    client = MTClient(request_delay=0)

    result = await _search_adult_page_one(client)

    assert result.succeeded is False
    assert "TimeoutError" in result.error
