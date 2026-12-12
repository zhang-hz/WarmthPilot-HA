"""Bridge API 响应与快照 JSON 的严格解析。

职责：
- 解析 ``GET /internal/v1/bridge/ping`` 与 ``POST /internal/v1/bridge/snapshot``
  的成功响应，校验契约字段类型/枚举/时间。
- 编码快照请求体，拒绝 NaN/Infinity 与超过 64 KiB 的请求。

边界：
- 不发起 HTTP；bridge_client.py 负责状态码、超时与响应体大小。
- 不执行命令；command.py 再次校验命令类型、过期、整数与本地限幅。
- 不依赖 Home Assistant。

关键不变量：
- HTTP 200 但 JSON/字段非法时抛出 ``BridgeProtocolError``，不能当作成功心跳。
- 未知的可选字段被容忍；必需字段缺失/类型错误被拒绝。
- 命令目标必须是 JSON 整数；31.0 也视为协议错误，不猜测取整。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .const import (
    API_VERSION,
    MAX_RESPONSE_BODY_BYTES,
    MAX_SNAPSHOT_BODY_BYTES,
    SERVER_FSM_STATES,
    SERVER_RUN_MODES,
)
from .errors import BridgeProtocolError
from .models import OutdoorCache
from .timeutil import TimeFormatError, parse_rfc3339


@dataclass(frozen=True)
class PingResult:
    """Validated ping response; used by the config flow only."""

    api_version: int
    server_time: datetime | None
    bridge_version: str | None


@dataclass(frozen=True)
class CommandData:
    """One server command, shape-validated but not yet range-validated."""

    id: int
    type: str
    target_temp_c: int
    issued_at: datetime
    expires_at: datetime
    reason_code: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class BridgeResponse:
    """Snapshot response after strict shape validation."""

    server_time: datetime | None
    bridge_state: str
    heartbeat_timeout_sec: int | None
    run_mode: str
    fsm_state: str
    fsm_reason: str | None
    outdoor: OutdoorCache | None
    command: CommandData | None
    server_instance_id: str | None = None


def _reject_constant(value: str) -> Any:
    raise ValueError(f"不允许的 JSON 常量: {value}")


def decode_json_object(
    body: bytes | bytearray | str | dict[str, Any],
    *,
    max_bytes: int = MAX_RESPONSE_BODY_BYTES,
    context: str = "响应",
) -> dict[str, Any]:
    """Decode a JSON object, enforcing size, UTF-8 and no NaN/Infinity.

    ``dict`` input is accepted for tests and config-flow fakes, but still validated
    as an object. Raises ``BridgeProtocolError`` for any decode failure.
    """
    if isinstance(body, dict):
        return body
    if isinstance(body, str):
        raw = body.encode("utf-8")
    elif isinstance(body, (bytes, bytearray)):
        raw = bytes(body)
    else:
        raise BridgeProtocolError(f"{context}不是 JSON 字节", "body")
    if len(raw) > max_bytes:
        raise BridgeProtocolError(f"{context}超过大小上限", "body")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise BridgeProtocolError(f"{context}不是 UTF-8", "body") from err
    try:
        decoded = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, json.JSONDecodeError) as err:
        raise BridgeProtocolError(f"{context}不是合法 JSON", "body") from err
    if not isinstance(decoded, dict):
        raise BridgeProtocolError(f"{context}顶层必须是对象", "body")
    return decoded


def encode_json(
    payload: dict[str, Any], *, max_bytes: int = MAX_SNAPSHOT_BODY_BYTES
) -> bytes:
    """Encode a snapshot request body with strict JSON rules.

    Raises:
        BridgeProtocolError: 含 NaN/Inf、无法序列化或超过请求体上限。
    """
    try:
        encoded = json.dumps(
            payload,
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError) as err:
        raise BridgeProtocolError("快照不能序列化为严格 JSON", "body") from err
    if len(encoded) > max_bytes:
        raise BridgeProtocolError("快照超过 64 KiB 请求体上限", "body")
    return encoded


def _require_mapping(body: dict[str, Any], field: str) -> dict[str, Any]:
    value = body.get(field)
    if not isinstance(value, dict):
        raise BridgeProtocolError(f"响应字段 {field} 必须是对象", field)
    return value


def _require_optional_str(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise BridgeProtocolError(f"响应字段 {field} 必须是字符串", field)
    return value


def _require_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise BridgeProtocolError(f"响应字段 {field} 必须是非空字符串", field)
    return value


def _require_int(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BridgeProtocolError(f"响应字段 {field} 必须是整数", field)
    return value


def _require_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise BridgeProtocolError(f"响应字段 {field} 必须是布尔值", field)
    return value


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BridgeProtocolError(f"响应字段 {field} 必须是数值", field)
    number = float(value)
    if not math.isfinite(number):
        raise BridgeProtocolError(f"响应字段 {field} 必须是有限数值", field)
    return number


def _time(value: Any, field: str) -> datetime:
    try:
        return parse_rfc3339(value)
    except TimeFormatError as err:
        raise BridgeProtocolError(f"响应字段 {field} 不是 RFC3339 时间", field) from err


def _not_ok_failure(body: dict[str, Any], context: str) -> BridgeProtocolError:
    error = body.get("error")
    if isinstance(error, str) and error:
        return BridgeProtocolError(f"{context}返回失败: {error}", "ok")
    return BridgeProtocolError(f"{context}缺少 ok=true", "ok")


def parse_ping_response(
    body: bytes | bytearray | str | dict[str, Any],
) -> PingResult:
    """Validate ping body and API version.

    Raises:
        BridgeProtocolError: ``ok`` 非 true、api_version 不匹配或可选字段类型错误。
    """
    decoded = decode_json_object(body, context="ping 响应")
    if decoded.get("ok") is not True:
        raise _not_ok_failure(decoded, "ping 响应")
    api_version = _require_int(decoded.get("api_version"), "api_version")
    if api_version != API_VERSION:
        raise BridgeProtocolError(
            f"不支持的桥接 API 版本 {api_version}（期望 {API_VERSION}）",
            "api_version",
        )
    server_time: datetime | None = None
    if decoded.get("server_time") is not None:
        server_time = _time(decoded.get("server_time"), "server_time")
    bridge_version = _require_optional_str(
        decoded.get("bridge_version"), "bridge_version"
    )
    return PingResult(api_version, server_time, bridge_version)


def parse_snapshot_response(
    body: bytes | bytearray | str | dict[str, Any],
) -> BridgeResponse:
    """Validate a snapshot response and return typed data.

    Raises:
        BridgeProtocolError: 任何必需字段/类型/枚举/时间非法。调用方必须把该错误
            视为心跳失败，不能更新 last_success_at。
    """
    decoded = decode_json_object(body, context="snapshot 响应")
    if decoded.get("ok") is not True:
        raise _not_ok_failure(decoded, "snapshot 响应")

    server_time: datetime | None = None
    if decoded.get("server_time") is not None:
        server_time = _time(decoded.get("server_time"), "server_time")

    bridge = _require_mapping(decoded, "bridge")
    bridge_state = _require_str(bridge.get("state"), "bridge.state")
    heartbeat_timeout_sec: int | None = None
    if bridge.get("heartbeat_timeout_sec") is not None:
        heartbeat_timeout_sec = _require_int(
            bridge.get("heartbeat_timeout_sec"), "bridge.heartbeat_timeout_sec"
        )
        if heartbeat_timeout_sec <= 0:
            raise BridgeProtocolError(
                "响应字段 bridge.heartbeat_timeout_sec 必须为正整数",
                "bridge.heartbeat_timeout_sec",
            )

    control = _require_mapping(decoded, "control")
    run_mode = _require_str(control.get("run_mode"), "control.run_mode")
    if run_mode not in SERVER_RUN_MODES:
        raise BridgeProtocolError(
            "响应字段 control.run_mode 枚举非法", "control.run_mode"
        )
    fsm_state = _require_str(control.get("fsm_state"), "control.fsm_state")
    if fsm_state not in SERVER_FSM_STATES:
        raise BridgeProtocolError(
            "响应字段 control.fsm_state 枚举非法", "control.fsm_state"
        )
    fsm_reason = _require_optional_str(control.get("fsm_reason"), "control.fsm_reason")

    # outdoor 是契约必需字段，可为 null；不能因为缺少天气而判定整个响应非法。
    if "outdoor" not in decoded:
        raise BridgeProtocolError("响应缺少字段 outdoor", "outdoor")
    outdoor = _parse_outdoor(decoded.get("outdoor"))

    if "command" not in decoded:
        raise BridgeProtocolError("响应缺少字段 command", "command")
    command = _parse_command(decoded.get("command"))

    server_instance_id = _require_optional_str(
        decoded.get("server_instance_id"), "server_instance_id"
    )
    return BridgeResponse(
        server_time=server_time,
        bridge_state=bridge_state,
        server_instance_id=server_instance_id,
        heartbeat_timeout_sec=heartbeat_timeout_sec,
        run_mode=run_mode,
        fsm_state=fsm_state,
        fsm_reason=fsm_reason,
        outdoor=outdoor,
        command=command,
    )


def _parse_outdoor(value: Any) -> OutdoorCache | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise BridgeProtocolError("响应字段 outdoor 必须是对象或 null", "outdoor")
    if "t_out" not in value:
        raise BridgeProtocolError("响应字段 outdoor 缺少 t_out", "outdoor.t_out")
    t_out_raw = value.get("t_out")
    stale = False
    if value.get("stale") is not None:
        stale = _require_bool(value.get("stale"), "outdoor.stale")
    if t_out_raw is None:
        fetched_at: datetime | None = None
        if value.get("fetched_at") is not None:
            fetched_at = _time(value.get("fetched_at"), "outdoor.fetched_at")
        return OutdoorCache(t_out_c=None, fetched_at=fetched_at, stale=stale)
    t_out = _finite_number(t_out_raw, "outdoor.t_out")
    if value.get("fetched_at") is None:
        # Tolerate a server/legacy cache with t_out but no timestamp. The value
        # is not usable for safety fallback (freshness cannot be established),
        # but it must not invalidate the whole heartbeat response.
        return OutdoorCache(t_out_c=t_out, fetched_at=None, stale=stale)
    fetched_at = _time(value.get("fetched_at"), "outdoor.fetched_at")
    return OutdoorCache(t_out_c=t_out, fetched_at=fetched_at, stale=stale)


def _parse_command(value: Any) -> CommandData | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise BridgeProtocolError("响应字段 command 必须是对象或 null", "command")
    command_id = _require_int(value.get("id"), "command.id")
    if command_id < 0:
        raise BridgeProtocolError("响应字段 command.id 不能为负", "command.id")
    command_type = _require_str(value.get("type"), "command.type")
    target = value.get("target_temp_c")
    if isinstance(target, bool) or not isinstance(target, int):
        raise BridgeProtocolError(
            "响应字段 command.target_temp_c 必须是整数", "command.target_temp_c"
        )
    issued_at = _time(value.get("issued_at"), "command.issued_at")
    expires_at = _time(value.get("expires_at"), "command.expires_at")
    if expires_at <= issued_at:
        raise BridgeProtocolError(
            "响应字段 command.expires_at 必须晚于 issued_at",
            "command.expires_at",
        )
    reason_code = _require_optional_str(value.get("reason_code"), "command.reason_code")
    reason = _require_optional_str(value.get("reason"), "command.reason")
    return CommandData(
        id=command_id,
        type=command_type,
        target_temp_c=target,
        issued_at=issued_at,
        expires_at=expires_at,
        reason_code=reason_code,
        reason=reason,
    )
