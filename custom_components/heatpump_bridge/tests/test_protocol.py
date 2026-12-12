"""Bridge 协议解析测试：合法形状、未知可选字段、malformed JSON/字段。"""

from __future__ import annotations

import json

import pytest

from custom_components.heatpump_bridge.errors import BridgeProtocolError
from custom_components.heatpump_bridge.protocol import (
    encode_json,
    parse_ping_response,
    parse_snapshot_response,
)


def _valid_response(**overrides):
    response = {
        "ok": True,
        "server_time": "2026-01-02T12:00:01Z",
        "server_instance_id": "server-test",
        "bridge": {"heartbeat_timeout_sec": 300, "state": "CONNECTED"},
        "outdoor": {
            "t_out": 6.4,
            "fetched_at": "2026-01-02T11:55:00Z",
            "stale": False,
        },
        "command": {
            "id": 42,
            "type": "control",
            "target_temp_c": 31,
            "issued_at": "2026-01-02T12:00:00Z",
            "expires_at": "2026-01-02T12:02:00Z",
            "reason_code": "active_adjust",
            "reason": "平滑调整",
        },
        "control": {
            "run_mode": "ACTIVE_CONTROL",
            "fsm_state": "ACTIVE_CONTROL",
            "fsm_reason": "所有输入健康",
        },
    }
    response.update(overrides)
    return response


def test_parse_valid_snapshot_response() -> None:
    parsed = parse_snapshot_response(json.dumps(_valid_response()).encode())
    assert parsed.bridge_state == "CONNECTED"
    assert parsed.heartbeat_timeout_sec == 300
    assert parsed.run_mode == "ACTIVE_CONTROL"
    assert parsed.fsm_state == "ACTIVE_CONTROL"
    assert parsed.server_instance_id == "server-test"
    assert parsed.outdoor is not None
    assert parsed.outdoor.t_out_c == 6.4
    assert parsed.command is not None
    assert parsed.command.id == 42
    assert parsed.command.target_temp_c == 31


def test_unknown_optional_fields_are_tolerated() -> None:
    response = _valid_response(extra_top_level={"future": True})
    response["bridge"]["future_field"] = 1
    response["command"]["future_field"] = "x"
    parsed = parse_snapshot_response(json.dumps(response).encode())
    assert parsed.command is not None


def test_command_null_and_outdoor_null_allowed() -> None:
    parsed = parse_snapshot_response(
        json.dumps(_valid_response(command=None, outdoor=None)).encode()
    )
    assert parsed.command is None
    assert parsed.outdoor is None


@pytest.mark.parametrize(
    "body",
    [
        b"{not json",
        b"[]",
        b"null",
        b'{"ok": true}',
        b'{"ok": false, "error": "invalid_snapshot"}',
    ],
)
def test_malformed_or_incomplete_response_rejected(body: bytes) -> None:
    with pytest.raises(BridgeProtocolError):
        parse_snapshot_response(body)


def test_missing_bridge_or_control_rejected() -> None:
    response = _valid_response()
    response.pop("bridge")
    with pytest.raises(BridgeProtocolError):
        parse_snapshot_response(json.dumps(response).encode())
    response = _valid_response()
    response.pop("control")
    with pytest.raises(BridgeProtocolError):
        parse_snapshot_response(json.dumps(response).encode())


def test_invalid_enum_and_types_rejected() -> None:
    with pytest.raises(BridgeProtocolError):
        parse_snapshot_response(
            json.dumps(
                _valid_response(
                    control={"run_mode": "BAD", "fsm_state": "ACTIVE_CONTROL"}
                )
            ).encode()
        )
    with pytest.raises(BridgeProtocolError):
        parse_snapshot_response(
            json.dumps(
                _valid_response(
                    control={"run_mode": "ACTIVE_CONTROL", "fsm_state": "BAD"}
                )
            ).encode()
        )
    with pytest.raises(BridgeProtocolError):
        parse_snapshot_response(
            json.dumps(_valid_response(server_time="not-a-time")).encode()
        )


@pytest.mark.parametrize("target", [31.0, 31.5, "31", True, None])
def test_command_target_must_be_json_integer(target) -> None:
    response = _valid_response()
    response["command"]["target_temp_c"] = target
    with pytest.raises(BridgeProtocolError):
        parse_snapshot_response(json.dumps(response).encode())


def test_command_expiry_must_be_after_issue() -> None:
    response = _valid_response()
    response["command"]["expires_at"] = response["command"]["issued_at"]
    with pytest.raises(BridgeProtocolError):
        parse_snapshot_response(json.dumps(response).encode())


def test_nan_and_infinity_rejected_in_transport_json() -> None:
    with pytest.raises(BridgeProtocolError):
        parse_snapshot_response(b'{"ok": true, "x": NaN}')
    with pytest.raises(BridgeProtocolError):
        parse_snapshot_response(b'{"ok": true, "x": Infinity}')


def test_snapshot_encoding_rejects_nan_and_size() -> None:
    with pytest.raises(BridgeProtocolError):
        encode_json({"value": float("nan")})
    with pytest.raises(BridgeProtocolError):
        encode_json({"value": "x" * (64 * 1024)})


def test_parse_ping_response() -> None:
    body = {
        "ok": True,
        "api_version": 1,
        "server_time": "2026-01-02T12:00:00Z",
        "bridge_version": "0.1.0",
    }
    parsed = parse_ping_response(body)
    assert parsed.api_version == 1
    assert parsed.bridge_version == "0.1.0"


@pytest.mark.parametrize(
    "body",
    [
        {"ok": False},
        {"ok": True, "api_version": 2},
        {"ok": True, "api_version": "1"},
        {"ok": True},
        {"ok": True, "api_version": 1, "server_time": "bad"},
    ],
)
def test_parse_ping_rejects_bad_body(body) -> None:
    with pytest.raises(BridgeProtocolError):
        parse_ping_response(body)


@pytest.mark.parametrize("command_type", ["control", "echo_probe", "echo_restore"])
def test_documented_echo_command_types_parse(command_type: str) -> None:
    response = _valid_response()
    response["command"]["type"] = command_type
    parsed = parse_snapshot_response(json.dumps(response).encode())
    assert parsed.command is not None
    assert parsed.command.type == command_type


def test_unknown_command_type_parses_for_safe_executor_rejection() -> None:
    response = _valid_response()
    response["command"]["type"] = "set_mode"
    parsed = parse_snapshot_response(json.dumps(response).encode())
    assert parsed.command is not None
    assert parsed.command.type == "set_mode"


def test_outdoor_t_out_without_fetched_at_is_parsed_but_unusable() -> None:
    body = _valid_response()
    body["outdoor"] = {"t_out": 6.4, "fetched_at": None, "stale": False}
    parsed = parse_snapshot_response(json.dumps(body).encode())
    assert parsed.outdoor is not None
    assert parsed.outdoor.t_out_c == 6.4
    assert parsed.outdoor.fetched_at is None
