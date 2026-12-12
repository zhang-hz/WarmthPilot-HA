"""BridgeClient 错误分类与响应处理测试（fake aiohttp session，无真实网络）。"""

from __future__ import annotations

import json
from typing import Any

import aiohttp
import pytest

from custom_components.heatpump_bridge.bridge_client import BridgeClient
from custom_components.heatpump_bridge.errors import (
    BridgeAuthError,
    BridgeClientError,
    BridgeConnectionError,
    BridgeProtocolError,
    BridgeRateLimitError,
    BridgeServerError,
    BridgeTimeoutError,
    ErrorKind,
)


class FakeContent:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def iter_chunked(self, size: int):
        for index in range(0, len(self._body), size):
            yield self._body[index : index + size]


class FakeResponse:
    def __init__(
        self,
        status: int,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self.content = FakeContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeRequest:
    def __init__(self, response=None, error: Exception | None = None) -> None:
        self._response = response
        self._error = error
        self.entered = False

    async def __aenter__(self):
        self.entered = True
        if self._error is not None:
            raise self._error
        return self._response

    async def __aexit__(self, exc_type, exc, tb):
        return False


class FakeSession:
    def __init__(self, response=None, error: Exception | None = None) -> None:
        self.response = response
        self.error = error
        self.calls: list[dict[str, Any]] = []
        self.closed = False
        self.detached = False

    def request(self, method: str, url: str, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        return FakeRequest(self.response, self.error)

    async def close(self) -> None:
        self.closed = True

    def detach(self) -> None:
        self.detached = True


VALID_SNAPSHOT_RESPONSE = {
    "ok": True,
    "server_time": "2026-01-02T12:00:01Z",
    "bridge": {"heartbeat_timeout_sec": 300, "state": "CONNECTED"},
    "outdoor": {"t_out": 6.4, "fetched_at": "2026-01-02T11:55:00Z", "stale": False},
    "command": None,
    "control": {"run_mode": "ACTIVE_CONTROL", "fsm_state": "ACTIVE_CONTROL"},
}


def _client(session: FakeSession, **kwargs) -> BridgeClient:
    return BridgeClient(
        base_url="http://100.64.0.10:8090",
        token="test-token-0123456789abcdef0123456789abcdef",
        session=session,
        timeout_sec=10.0,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_snapshot_success_and_headers() -> None:
    session = FakeSession(
        FakeResponse(200, json.dumps(VALID_SNAPSHOT_RESPONSE).encode())
    )
    client = _client(session)
    parsed = await client.async_post_snapshot({"observed_at": "x"})
    assert parsed.fsm_state == "ACTIVE_CONTROL"
    call = session.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "http://100.64.0.10:8090/internal/v1/bridge/snapshot"
    assert (
        call["headers"]["X-Bridge-Token"]
        == "test-token-0123456789abcdef0123456789abcdef"
    )
    assert call["allow_redirects"] is False
    assert call["data"] == b'{"observed_at":"x"}'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "exception", "kind"),
    [
        (401, BridgeAuthError, ErrorKind.AUTH),
        (403, BridgeAuthError, ErrorKind.AUTH),
        (429, BridgeRateLimitError, ErrorKind.RATE_LIMIT),
        (500, BridgeServerError, ErrorKind.SERVER),
        (503, BridgeServerError, ErrorKind.SERVER),
        (400, BridgeClientError, ErrorKind.CLIENT),
        (302, BridgeClientError, ErrorKind.CLIENT),
    ],
)
async def test_http_status_classification(status, exception, kind) -> None:
    session = FakeSession(FakeResponse(status, b'{"error":"x"}', {"Retry-After": "12"}))
    client = _client(session)
    with pytest.raises(exception) as err:
        await client.async_post_snapshot({"observed_at": "x"})
    assert err.value.kind is kind
    if status == 429:
        assert err.value.retry_after_sec == 12


@pytest.mark.asyncio
async def test_malformed_json_is_protocol_error_not_success() -> None:
    session = FakeSession(FakeResponse(200, b"<html>proxy login</html>"))
    client = _client(session)
    with pytest.raises(BridgeProtocolError):
        await client.async_post_snapshot({"observed_at": "x"})


@pytest.mark.asyncio
async def test_invalid_snapshot_fields_are_protocol_error() -> None:
    body = dict(VALID_SNAPSHOT_RESPONSE)
    body["command"] = {
        "id": 1,
        "type": "control",
        "target_temp_c": 31.5,
        "issued_at": "2026-01-02T12:00:00Z",
        "expires_at": "2026-01-02T12:02:00Z",
    }
    session = FakeSession(FakeResponse(200, json.dumps(body).encode()))
    client = _client(session)
    with pytest.raises(BridgeProtocolError):
        await client.async_post_snapshot({"observed_at": "x"})


@pytest.mark.asyncio
async def test_oversized_response_rejected() -> None:
    session = FakeSession(FakeResponse(200, b"x" * (256 * 1024 + 1)))
    client = _client(session)
    with pytest.raises(BridgeProtocolError):
        await client.async_post_snapshot({"observed_at": "x"})


@pytest.mark.asyncio
async def test_timeout_and_connection_errors() -> None:
    timeout_session = FakeSession(error=TimeoutError())
    with pytest.raises(BridgeTimeoutError):
        await _client(timeout_session).async_post_snapshot({"observed_at": "x"})

    connection_session = FakeSession(error=aiohttp.ClientConnectionError("nope"))
    with pytest.raises(BridgeConnectionError):
        await _client(connection_session).async_post_snapshot({"observed_at": "x"})


@pytest.mark.asyncio
async def test_ping_success() -> None:
    session = FakeSession(
        FakeResponse(
            200,
            json.dumps(
                {"ok": True, "api_version": 1, "bridge_version": "0.1.0"}
            ).encode(),
        )
    )
    client = _client(session)
    result = await client.async_ping()
    assert result.api_version == 1
    assert session.calls[0]["method"] == "GET"
    assert session.calls[0]["url"].endswith("/internal/v1/bridge/ping")


@pytest.mark.asyncio
async def test_ping_auth_failure() -> None:
    session = FakeSession(FakeResponse(401))
    client = _client(session)
    with pytest.raises(BridgeAuthError):
        await client.async_ping()


@pytest.mark.asyncio
async def test_close_only_detaches_owned_session() -> None:
    """Never close HA's shared connector: only detach the owned session."""
    owned = FakeSession(FakeResponse(200))
    client = _client(owned, owns_session=True)
    await client.async_close()
    assert owned.detached is True
    assert owned.closed is False

    shared = FakeSession(FakeResponse(200))
    client = _client(shared, owns_session=False)
    await client.async_close()
    assert shared.detached is False
    assert shared.closed is False


@pytest.mark.asyncio
async def test_rate_limit_reads_go_retry_after_body() -> None:
    session = FakeSession(
        FakeResponse(429, b'{"error":"bridge_rate_limited","retry_after_sec":7}')
    )
    client = _client(session)
    with pytest.raises(BridgeRateLimitError) as err:
        await client.async_post_snapshot({"observed_at": "x"})
    assert err.value.retry_after_sec == 7
