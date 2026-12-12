"""aiohttp Bridge API 客户端。

职责：
- 复用注入的 aiohttp ClientSession，向配置的 Bridge URL 发送 ping/snapshot。
- 把 HTTP 状态、超时、连接、非法 JSON 映射为 errors.py 的稳定异常。
- 限制响应体大小，禁止重定向，避免把 ``X-Bridge-Token`` 泄漏到其他主机。

边界：
- 不读取 HA 实体、不构造快照、不执行命令。
- 不记录 URL 查询、Token、Cookie 或响应体；日志由协调器记录分类后的错误。
- 配置流可用 HA 共享 session；协调器持有自己的 session 并在卸载时 detach，
  绝不 close HA 的共享 connector。

关键不变量：
- 仅成功解析的状态码 200 + 合法 JSON 才返回；malformed JSON 绝不视作心跳成功。
- 401/403、429、5xx、其他 4xx、超时、连接失败彼此可区分。
"""

from __future__ import annotations

import json
from typing import Any

import aiohttp

from .const import (
    MAX_PING_BODY_BYTES,
    MAX_RESPONSE_BODY_BYTES,
)
from .errors import (
    BridgeAuthError,
    BridgeClientError,
    BridgeConnectionError,
    BridgeProtocolError,
    BridgeRateLimitError,
    BridgeServerError,
    BridgeTimeoutError,
)
from .protocol import (
    BridgeResponse,
    PingResult,
    encode_json,
    parse_ping_response,
    parse_snapshot_response,
)

_PING_PATH = "/internal/v1/bridge/ping"
_SNAPSHOT_PATH = "/internal/v1/bridge/snapshot"


def snapshot_timeout_for_poll(poll_interval_sec: int) -> float:
    """Request timeout for one snapshot; always shorter than the poll interval.

    Poll interval minimum is 10 s, so a 3–10 s timeout never overlaps the next
    scheduled update. Shared by config-entry setup and the coordinator.
    """
    return max(3.0, min(10.0, float(poll_interval_sec) - 1.0))


class BridgeClient:
    """HTTP client for the two internal bridge endpoints.

    Args:
        base_url: 已校验的 ``scheme://host:port``。
        token: Bridge Token。
        session: 复用的 aiohttp ClientSession。
        timeout_sec: 单次 snapshot 请求总超时；必须小于轮询周期。
        owns_session: 是否由本客户端在卸载时 detach 会话（协调器为 True，config flow 为 False）。
        ping_timeout_sec: ping 请求超时（配置流使用）。
    """

    def __init__(
        self,
        *,
        base_url: str,
        token: str,
        session: aiohttp.ClientSession,
        timeout_sec: float,
        owns_session: bool = False,
        ping_timeout_sec: float = 10.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._session = session
        self._timeout_sec = timeout_sec
        self._owns_session = owns_session
        self._ping_timeout_sec = ping_timeout_sec

    def _headers(self) -> dict[str, str]:
        return {
            "X-Bridge-Token": self._token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        timeout_sec: float,
        body: bytes | None,
        max_body_bytes: int,
    ) -> bytes:
        url = f"{self._base_url}{path}"
        timeout = aiohttp.ClientTimeout(total=timeout_sec)
        try:
            async with self._session.request(
                method,
                url,
                data=body,
                headers=self._headers(),
                timeout=timeout,
                allow_redirects=False,
            ) as response:
                status = response.status
                if status in (401, 403):
                    raise BridgeAuthError(status)
                if status == 429:
                    retry_after = _parse_retry_after(
                        response.headers.get("Retry-After")
                    )
                    if retry_after is None:
                        try:
                            limited_body = await _read_limited(response, 4096)
                        except BridgeProtocolError:
                            limited_body = b""
                        retry_after = _parse_retry_after_body(limited_body)
                    raise BridgeRateLimitError(retry_after)
                if 500 <= status <= 599:
                    raise BridgeServerError(status)
                if status != 200:
                    raise BridgeClientError(status)
                return await _read_limited(response, max_body_bytes)
        except TimeoutError as err:
            raise BridgeTimeoutError() from err
        except aiohttp.ClientError as err:
            raise BridgeConnectionError() from err

    async def async_ping(self) -> PingResult:
        """GET ``/internal/v1/bridge/ping`` and validate the response.

        Raises:
            BridgeAuthError: 401/403。
            BridgeRateLimitError / BridgeServerError / BridgeClientError:
                非 2xx。
            BridgeTimeoutError / BridgeConnectionError: 网络失败。
            BridgeProtocolError: 200 但非法 JSON/字段/API 版本。
        """
        body = await self._request(
            "GET",
            _PING_PATH,
            timeout_sec=self._ping_timeout_sec,
            body=None,
            max_body_bytes=MAX_PING_BODY_BYTES,
        )
        return parse_ping_response(body)

    async def async_post_snapshot(self, payload: dict[str, Any]) -> BridgeResponse:
        """POST one snapshot and strictly parse the response.

        The caller must treat any exception as a failed heartbeat; no command is
        executed from a partially parsed response.
        """
        body = encode_json(payload)
        response_body = await self._request(
            "POST",
            _SNAPSHOT_PATH,
            timeout_sec=self._timeout_sec,
            body=body,
            max_body_bytes=MAX_RESPONSE_BODY_BYTES,
        )
        return parse_snapshot_response(response_body)

    async def async_close(self) -> None:
        """Detach the owned session without closing HA's shared connector.

        Sessions created by ``async_create_clientsession`` wrap a connector
        shared by all HA integrations using the same SSL settings. Closing the
        session closes that connector and can break unrelated integrations, so
        only detach it. Config-flow clients use the shared HA session and are
        left alone.
        """
        if self._owns_session:
            self._session.detach()


async def _read_limited(response: aiohttp.ClientResponse, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.content.iter_chunked(8192):
        total += len(chunk)
        if total > max_bytes:
            raise BridgeProtocolError("桥接响应体超过大小上限", "body")
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_retry_after_body(body: bytes) -> int | None:
    """Read Go's ``{"retry_after_sec": N}`` 429 body without logging it."""
    try:
        decoded = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    value = decoded.get("retry_after_sec") if isinstance(decoded, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _parse_retry_after(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value.strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


async def async_ping_bridge(
    *,
    base_url: str,
    token: str,
    session: aiohttp.ClientSession,
    timeout_sec: float = 10.0,
) -> PingResult:
    """One-shot ping helper used by the config flow with a shared session."""
    client = BridgeClient(
        base_url=base_url,
        token=token,
        session=session,
        timeout_sec=timeout_sec,
        owns_session=False,
        ping_timeout_sec=timeout_sec,
    )
    return await client.async_ping()
