"""配置校验纯单元测试：URL/Token/数值/曲线/实体域。"""

from __future__ import annotations

import copy

import pytest

from custom_components.heatpump_bridge.const import (
    CONF_AUX_INDOOR_TEMP_1_ENTITY,
    CONF_AUX_INDOOR_TEMP_2_ENTITY,
    CONF_AUX_INDOOR_TEMP_3_ENTITY,
    CONF_AVAILABILITY_FRESHNESS,
    CONF_FORCE_OBSERVE,
    CONNECTION_KEYS,
)
from custom_components.heatpump_bridge.validation import (
    ConfigValidationError,
    validate_bridge_token,
    validate_config,
    validate_connection,
    validate_safe_curve,
    validate_safety,
    validate_server_url,
)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://bridge.example.com:8443", "https://bridge.example.com:8443"),
        ("https://203.0.113.10:8090/", "https://203.0.113.10:8090"),
        ("http://100.64.0.10:8090", "http://100.64.0.10:8090"),
        ("http://127.0.0.1:8090", "http://127.0.0.1:8090"),
        ("http://[::1]:8090", "http://[::1]:8090"),
        ("http://localhost:8090", "http://localhost:8090"),
        ("http://ha.tail1234.ts.net:8090", "http://ha.tail1234.ts.net:8090"),
    ],
)
def test_server_url_allowed(url: str, expected: str) -> None:
    assert validate_server_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "http://203.0.113.10:8090",
        "http://bridge.example.com",
        "http://198.51.100.10:8090",
        "http://0.0.0.0:8090",
        "ftp://100.64.0.10:8090",
        "http://100.64.0.10:8090/path",
        "http://100.64.0.10:8090/?x=1",
        "http://user:pass@100.64.0.10:8090",
        "http://100.64.0.10:99999",
        "not a url",
        "",
    ],
)
def test_server_url_rejected(url: str) -> None:
    with pytest.raises(ConfigValidationError):
        validate_server_url(url)


@pytest.mark.parametrize(
    "token",
    [
        "",
        "short",
        "a" * 31,
        "a" * 32 + " with space",
        "a" * 31 + "é",
        "a" * 31 + "\n",
    ],
)
def test_bridge_token_rejected(token: str) -> None:
    with pytest.raises(ConfigValidationError):
        validate_bridge_token(token)


def test_bridge_token_minimum_accepted() -> None:
    token = "a" * 32
    assert validate_bridge_token(token) == token


def test_connection_rejects_wrong_entity_domain(base_config: dict) -> None:
    bad = {key: base_config[key] for key in CONNECTION_KEYS}
    bad["supply_temp_entity"] = "climate.not_a_sensor"
    with pytest.raises(ConfigValidationError) as err:
        validate_connection(bad)
    assert err.value.field == "supply_temp_entity"


def test_connection_rejects_unknown_field(base_config: dict) -> None:
    bad = {key: base_config[key] for key in CONNECTION_KEYS}
    bad["extra_field"] = 1
    with pytest.raises(ConfigValidationError) as err:
        validate_connection(bad)
    assert err.value.code == "unknown_field"


def test_safety_defaults_and_ranges() -> None:
    safety = validate_safety({})
    assert safety["poll_interval_sec"] == 15
    assert safety["min_target_c"] == 25
    assert safety["max_target_c"] == 38
    assert safety["safe_curve"][0] == {"outdoor_c": 15, "supply_c": 27}
    assert safety["notify_service"] is None
    assert safety[CONF_AVAILABILITY_FRESHNESS] is False


def test_availability_freshness_accepts_only_bool() -> None:
    assert (
        validate_safety({CONF_AVAILABILITY_FRESHNESS: True})[
            CONF_AVAILABILITY_FRESHNESS
        ]
        is True
    )
    for bad in (1, 0, "true", None):
        with pytest.raises(ConfigValidationError) as err:
            validate_safety({CONF_AVAILABILITY_FRESHNESS: bad})
        assert err.value.code == "invalid_boolean"


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("poll_interval_sec", 9, "out_of_range"),
        ("poll_interval_sec", 301, "out_of_range"),
        ("heartbeat_timeout_sec", 59, "out_of_range"),
        ("sensor_timeout_sec", 3601, "out_of_range"),
        ("min_target_c", 4, "out_of_range"),
        ("max_target_c", 61, "out_of_range"),
        ("weather_cache_max_age_sec", 59, "out_of_range"),
        ("max_command_age_sec", 59, "out_of_range"),
        ("min_target_c", 38, "min_not_less_than_max"),
    ],
)
def test_safety_rejects_bad_values(field: str, value: int, code: str) -> None:
    with pytest.raises(ConfigValidationError) as err:
        validate_safety({field: value})
    assert err.value.code == code


def test_safety_min_must_be_less_than_max() -> None:
    with pytest.raises(ConfigValidationError) as err:
        validate_safety({"min_target_c": 38, "max_target_c": 25})
    assert err.value.field == "max_target_c"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True, "hot"])
def test_safety_rejects_non_finite_number(value) -> None:
    with pytest.raises(ConfigValidationError):
        validate_safety({"default_outdoor_c": value})


def test_safe_curve_requires_three_distinct_points() -> None:
    with pytest.raises(ConfigValidationError):
        validate_safe_curve(
            [
                {"outdoor_c": 15, "supply_c": 27},
                {"outdoor_c": 5, "supply_c": 31},
            ]
        )
    with pytest.raises(ConfigValidationError) as err:
        validate_safe_curve(
            [
                {"outdoor_c": 15, "supply_c": 27},
                {"outdoor_c": 15, "supply_c": 31},
                {"outdoor_c": -5, "supply_c": 35},
            ]
        )
    assert err.value.code == "duplicate_curve_outdoor"


def test_notify_service_validation() -> None:
    safety = validate_safety({"notify_service": "notify.mobile_app_phone"})
    assert safety["notify_service"] == "notify.mobile_app_phone"
    with pytest.raises(ConfigValidationError):
        validate_safety({"notify_service": "mobile_app_phone"})
    with pytest.raises(ConfigValidationError):
        validate_safety({"notify_service": "notify."})


def test_full_config_roundtrip(base_config: dict) -> None:
    original = copy.deepcopy(base_config)
    assert validate_config(original) == original


def test_full_config_rejects_unknown_field(base_config: dict) -> None:
    bad = dict(base_config)
    bad["unknown_option"] = "x"
    with pytest.raises(ConfigValidationError):
        validate_config(bad)


@pytest.mark.parametrize(
    ("poll", "heartbeat", "sensor", "field"),
    [
        (300, 60, 300, "heartbeat_timeout_sec"),
        (300, 600, 60, "sensor_timeout_sec"),
        (60, 60, 300, "heartbeat_timeout_sec"),
    ],
)
def test_poll_must_be_shorter_than_timeouts(
    poll: int, heartbeat: int, sensor: int, field: str
) -> None:
    with pytest.raises(ConfigValidationError) as err:
        validate_safety(
            {
                "poll_interval_sec": poll,
                "heartbeat_timeout_sec": heartbeat,
                "sensor_timeout_sec": sensor,
            }
        )
    assert err.value.field == field
    assert err.value.code == "timeout_must_exceed_poll"


def test_connection_accepts_auxiliary_indoor_temperatures(base_config: dict) -> None:
    raw = {key: base_config[key] for key in CONNECTION_KEYS}
    raw[CONF_AUX_INDOOR_TEMP_1_ENTITY] = "sensor.office"
    raw[CONF_AUX_INDOOR_TEMP_2_ENTITY] = "sensor.kitchen"
    raw[CONF_AUX_INDOOR_TEMP_3_ENTITY] = "sensor.attic"
    normalized = validate_connection(raw)
    assert normalized[CONF_AUX_INDOOR_TEMP_1_ENTITY] == "sensor.office"
    assert normalized[CONF_AUX_INDOOR_TEMP_2_ENTITY] == "sensor.kitchen"
    assert normalized[CONF_AUX_INDOOR_TEMP_3_ENTITY] == "sensor.attic"


def test_force_observe_defaults_false_and_accepts_only_bool() -> None:
    assert validate_safety({})[CONF_FORCE_OBSERVE] is False
    assert validate_safety({CONF_FORCE_OBSERVE: True})[CONF_FORCE_OBSERVE] is True
    with pytest.raises(ConfigValidationError) as exc:
        validate_safety({CONF_FORCE_OBSERVE: "yes"})
    assert exc.value.field == CONF_FORCE_OBSERVE
