"""快照构造纯单元测试：字段集、年龄、无效值、climate 回退与多房间 map。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import FakeStates, utc

from custom_components.heatpump_bridge.const import (
    CONF_AUX_INDOOR_TEMP_1_ENTITY,
    CONF_AUX_INDOOR_TEMP_2_ENTITY,
    CONF_AUX_INDOOR_TEMP_3_ENTITY,
    CONF_AVAILABILITY_FRESHNESS,
    CORE_SENSOR_FIELDS,
    SNAPSHOT_AGE_FIELDS,
    SNAPSHOT_SENSOR_FIELDS,
)
from custom_components.heatpump_bridge.snapshot import SnapshotBuilder, build_t_in_map


def _set_standard_states(states: FakeStates, now) -> None:
    states.set("sensor.supply", "35.2", last_updated=now - timedelta(seconds=3))
    states.set("sensor.return", "31.4", last_updated=now - timedelta(seconds=3))
    states.set("sensor.floor_supply", "33.2", last_updated=now - timedelta(seconds=3))
    states.set("sensor.floor_return", "28.1", last_updated=now - timedelta(seconds=3))
    states.set("sensor.indoor", "22.1", last_updated=now - timedelta(seconds=20))
    states.set(
        "sensor.comp_actual_freq", "42.0", last_updated=now - timedelta(seconds=3)
    )
    states.set(
        "sensor.comp_target_freq", "45.0", last_updated=now - timedelta(seconds=3)
    )
    states.set("sensor.indoor_bedroom", "21.5", last_updated=now - timedelta(seconds=1))
    states.set(
        "climate.living_heatpump",
        "heat",
        last_updated=now - timedelta(seconds=3),
        temperature=32.0,
    )
    states.set(
        "sensor.outdoor_fallback", "4.5", last_updated=now - timedelta(seconds=5)
    )


def test_snapshot_exact_shape_and_values(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12, 0, 0)
    states = FakeStates()
    _set_standard_states(states, now)
    built = SnapshotBuilder(base_config, states.get).build(now, 41)
    payload = built.payload

    assert set(payload) == {
        "observed_at",
        "source",
        "bridge_version",
        "sensors",
        "ages",
        "last_applied_command_id",
    }
    assert set(payload["sensors"]) == set(SNAPSHOT_SENSOR_FIELDS)
    assert set(payload["ages"]) == set(SNAPSHOT_AGE_FIELDS)
    assert "comp_active" not in payload["sensors"]
    assert "t_out" not in payload["sensors"]
    assert payload["observed_at"] == "2026-01-02T12:00:00Z"
    assert payload["source"] == "home_assistant"
    assert payload["sensors"]["t_sup_hp"] == 35.2
    assert payload["sensors"]["t_sup_fh"] == 33.2
    assert payload["sensors"]["t_ret_hp"] == 31.4
    assert payload["sensors"]["t_ret_fh"] == 28.1
    assert payload["sensors"]["t_in_primary"] == 22.1
    assert payload["sensors"]["comp_freq_hz"] == 42.0
    assert payload["sensors"]["comp_target_freq_hz"] == 45.0
    assert payload["sensors"]["hp_target_temp_reported"] == 32.0
    assert payload["sensors"]["hp_mode_reported"] == "heat"
    assert payload["sensors"]["t_in_map"] == {"secondary_indoor": 21.5}
    assert payload["ages"]["t_sup_hp"] == 3
    assert payload["ages"]["t_sup_fh"] == 3
    assert payload["ages"]["t_in_primary"] == 20
    assert payload["ages"]["hp_mode_reported"] == 3
    assert payload["ages"]["hp_target_temp_reported"] == 3
    assert payload["last_applied_command_id"] == 41
    assert built.climate_readable is True
    assert built.reported_target_c == 32.0
    assert built.fallback_outdoor_c == 4.5
    assert set(built.core_health) == set(CORE_SENSOR_FIELDS)
    assert all(health.available for health in built.core_health.values())


def test_availability_freshness_reports_zero_age_for_readable_values(
    base_config: dict,
) -> None:
    """米家等仅变化上报：开启后可用实体不再因 last_reported 旧而 stale。"""
    now = utc(2026, 1, 2, 12, 0, 0)
    old = now - timedelta(seconds=3600)
    config = {**base_config, CONF_AVAILABILITY_FRESHNESS: True}
    states = FakeStates()
    states.set("sensor.supply", "35.2", last_updated=old, last_reported=old)
    states.set("sensor.return", "31.4", last_updated=old, last_reported=old)
    states.set("sensor.floor_supply", "33.2", last_updated=old, last_reported=old)
    states.set("sensor.floor_return", "28.1", last_updated=old, last_reported=old)
    states.set("sensor.indoor", "22.1", last_updated=old, last_reported=old)
    states.set("sensor.indoor_bedroom", "21.5", last_updated=old, last_reported=old)
    states.set("sensor.comp_actual_freq", "42.0", last_updated=old, last_reported=old)
    states.set("sensor.comp_target_freq", "45.0", last_updated=old, last_reported=old)
    states.set("sensor.outdoor_fallback", "4.5", last_updated=old, last_reported=old)
    states.set(
        "climate.living_heatpump",
        "heat",
        last_updated=old,
        last_reported=old,
        temperature=32.0,
    )

    built = SnapshotBuilder(config, states.get).build(now, None)

    assert set(built.payload["ages"]) == set(SNAPSHOT_AGE_FIELDS)
    assert all(age == 0 for age in built.payload["ages"].values())
    assert all(
        health.available and health.age_sec == 0
        for health in built.core_health.values()
    )
    assert built.payload["sensors"]["t_in_primary"] == 22.1


def test_availability_freshness_still_faults_unavailable_values(
    base_config: dict,
) -> None:
    """可读才新鲜；unknown/unavailable 仍按 timeout 计故障。"""
    now = utc(2026, 1, 2, 12, 0, 0)
    config = {**base_config, CONF_AVAILABILITY_FRESHNESS: True}
    states = FakeStates()
    _set_standard_states(states, now)
    states.set(
        "sensor.indoor",
        "unavailable",
        last_updated=now - timedelta(seconds=3600),
        last_reported=now - timedelta(seconds=3600),
    )

    built = SnapshotBuilder(config, states.get).build(now, None)

    assert built.payload["sensors"]["t_in_primary"] is None
    assert (
        built.payload["ages"]["t_in_primary"] >= base_config["sensor_timeout_sec"] + 1
    )
    assert built.core_health["t_in_primary"].available is False


@pytest.mark.parametrize(
    ("entity_id", "state"),
    [
        ("sensor.supply", "unknown"),
        ("sensor.return", "unavailable"),
        ("sensor.floor_supply", "NaN"),
        ("sensor.indoor", "not-a-number"),
        ("sensor.floor_return", "NaN"),
    ],
)
def test_invalid_values_are_null_with_floored_age(
    base_config: dict, entity_id: str, state: str
) -> None:
    now = utc(2026, 1, 2, 12, 0, 0)
    states = FakeStates()
    _set_standard_states(states, now)
    states.set(entity_id, state, last_updated=now - timedelta(seconds=1))
    payload = SnapshotBuilder(base_config, states.get).build(now, None).payload

    field = {
        "sensor.supply": "t_sup_hp",
        "sensor.return": "t_ret_hp",
        "sensor.floor_supply": "t_sup_fh",
        "sensor.indoor": "t_in_primary",
        "sensor.floor_return": "t_ret_fh",
    }[entity_id]
    assert payload["sensors"][field] is None
    assert payload["ages"][field] >= base_config["sensor_timeout_sec"] + 1


def test_infinity_is_invalid_even_as_float_state(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12, 0, 0)
    states = FakeStates()
    _set_standard_states(states, now)
    states.set("sensor.supply", str(float("inf")), last_updated=now)
    built = SnapshotBuilder(base_config, states.get).build(now, None)
    assert built.payload["sensors"]["t_sup_hp"] is None
    assert built.payload["ages"]["t_sup_hp"] >= base_config["sensor_timeout_sec"] + 1


def test_missing_entities_and_optional_map(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12, 0, 0)
    states = FakeStates()
    _set_standard_states(states, now)
    states.remove("sensor.floor_return")
    states.remove("sensor.floor_supply")
    states.remove("sensor.comp_actual_freq")
    states.remove("sensor.comp_target_freq")
    states.remove("sensor.indoor_bedroom")
    built = SnapshotBuilder(base_config, states.get).build(now, None)
    payload = built.payload

    assert payload["sensors"]["t_ret_fh"] is None
    assert payload["sensors"]["t_sup_fh"] is None
    assert payload["sensors"]["comp_freq_hz"] is None
    assert payload["sensors"]["comp_target_freq_hz"] is None
    assert payload["sensors"]["t_in_map"] == {}
    # 非核心输入缺失不改变核心健康度。
    assert all(built.core_health[field].available for field in CORE_SENSOR_FIELDS)


def test_climate_target_temp_fallback_and_unavailable(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12, 0, 0)
    states = FakeStates()
    _set_standard_states(states, now)
    states.set(
        "climate.living_heatpump",
        "heat",
        last_updated=now - timedelta(seconds=4),
        temperature=None,
        target_temp=30.5,
    )
    payload = SnapshotBuilder(base_config, states.get).build(now, None).payload
    assert payload["sensors"]["hp_target_temp_reported"] == 30.5
    assert payload["ages"]["hp_target_temp_reported"] == 4

    states.set(
        "climate.living_heatpump",
        "unavailable",
        last_updated=now - timedelta(seconds=2),
        temperature=None,
    )
    built = SnapshotBuilder(base_config, states.get).build(now, None)
    assert built.payload["sensors"]["hp_mode_reported"] is None
    assert built.payload["sensors"]["hp_target_temp_reported"] is None
    assert (
        built.payload["ages"]["hp_mode_reported"]
        >= base_config["sensor_timeout_sec"] + 1
    )
    assert (
        built.payload["ages"]["hp_target_temp_reported"]
        >= base_config["sensor_timeout_sec"] + 1
    )
    assert built.climate_readable is False
    assert built.reported_target_c is None


def test_climate_unknown_mode_makes_unreadable(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12, 0, 0)
    states = FakeStates()
    _set_standard_states(states, now)
    states.set(
        "climate.living_heatpump",
        "unknown",
        last_updated=now,
        temperature=32.0,
    )
    built = SnapshotBuilder(base_config, states.get).build(now, None)
    assert built.payload["sensors"]["hp_mode_reported"] is None
    assert built.payload["sensors"]["hp_target_temp_reported"] is None
    assert built.climate_readable is False


def test_future_last_updated_age_clamped_to_zero(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12, 0, 0)
    states = FakeStates()
    _set_standard_states(states, now)
    states.set("sensor.supply", "35.0", last_updated=now + timedelta(seconds=30))
    payload = SnapshotBuilder(base_config, states.get).build(now, None).payload
    assert payload["ages"]["t_sup_hp"] == 0


def test_stale_but_valid_value_keeps_actual_age(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12, 0, 0)
    states = FakeStates()
    _set_standard_states(states, now)
    states.set("sensor.supply", "35.0", last_updated=now - timedelta(seconds=901))
    built = SnapshotBuilder(base_config, states.get).build(now, None)
    assert built.payload["sensors"]["t_sup_hp"] == 35.0
    assert built.payload["ages"]["t_sup_hp"] == 901
    assert built.core_health["t_sup_hp"].available is True
    assert built.core_health["t_sup_hp"].age_sec == 901


def test_t_in_map_multi_room_shape_cap_and_invalid_values() -> None:
    rooms = {f"room_{index}": 20.0 + index for index in range(25)}
    rooms["bad"] = "unknown"
    mapped = build_t_in_map(rooms)
    assert isinstance(mapped, dict)
    assert len(mapped) == 20
    assert all(isinstance(key, str) for key in mapped)
    assert all(isinstance(value, float) for value in mapped.values())
    assert "bad" not in mapped


def test_freshness_uses_last_reported_not_last_updated(base_config: dict) -> None:
    """HA 只会在状态变化时刷新 last_updated；同一读数重复上报必须保持新鲜。

    供应/回水温度可能在 300 秒内保持同一 0.1°C 值，但集成每次轮询都在上报。
    如果按 last_updated 计算年龄，本地看门狗会误判 SENSOR_FAULT，服务端也会
    因 age 超时阻塞命令。数据年龄必须使用 last_reported。
    """
    now = utc(2026, 1, 2, 12, 0, 0)
    states = FakeStates()
    _set_standard_states(states, now)
    old = now - timedelta(seconds=901)
    states.set(
        "sensor.supply",
        "35.2",
        last_updated=old,
        last_reported=now - timedelta(seconds=4),
    )
    states.set(
        "climate.living_heatpump",
        "heat",
        last_updated=old,
        last_reported=now - timedelta(seconds=6),
        temperature=32.0,
    )
    states.set(
        "sensor.comp_actual_freq",
        "42.0",
        last_updated=old,
        last_reported=now - timedelta(seconds=2),
    )
    states.set(
        "sensor.comp_target_freq",
        "45.0",
        last_updated=old,
        last_reported=now - timedelta(seconds=2),
    )

    built = SnapshotBuilder(base_config, states.get).build(now, None)

    assert built.payload["ages"]["t_sup_hp"] == 4
    assert built.payload["ages"]["hp_target_temp_reported"] == 6
    assert built.payload["ages"]["hp_mode_reported"] == 6
    assert built.payload["ages"]["comp_freq_hz"] == 2
    assert built.payload["ages"]["comp_target_freq_hz"] == 2
    assert built.core_health["t_sup_hp"].age_sec == 4
    # changed_at 仍是状态变化时间，用于连续 unavailable 的计时。
    assert built.core_health["t_sup_hp"].changed_at == old


def test_temperature_units_are_converted_to_celsius(base_config: dict) -> None:
    """The Go contract is Celsius; HA sensors and climate attributes may be °F."""
    now = utc(2026, 1, 2, 12, 0, 0)
    states = FakeStates()
    _set_standard_states(states, now)
    states.set(
        "sensor.supply",
        "95.0",
        last_updated=now,
        unit_of_measurement="°F",
    )
    states.set(
        "sensor.indoor_bedroom",
        "70.7",
        last_updated=now,
        unit_of_measurement="°F",
    )
    states.set(
        "sensor.outdoor_fallback",
        "40.1",
        last_updated=now,
        unit_of_measurement="°F",
    )
    states.set(
        "climate.living_heatpump",
        "heat",
        last_updated=now,
        temperature=89.6,
    )
    built = SnapshotBuilder(base_config, states.get, ha_temperature_unit="°F").build(
        now, None
    )

    assert built.payload["sensors"]["t_sup_hp"] == pytest.approx(35.0)
    assert built.payload["sensors"]["hp_target_temp_reported"] == pytest.approx(32.0)
    assert built.payload["sensors"]["t_in_map"] == {
        "secondary_indoor": pytest.approx(21.5)
    }
    assert built.reported_target_c == pytest.approx(32.0)
    assert built.fallback_outdoor_c == pytest.approx(4.5)
    assert built.core_health["t_sup_hp"].available is True


def test_unknown_temperature_unit_is_rejected(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12, 0, 0)
    states = FakeStates()
    _set_standard_states(states, now)
    states.set(
        "sensor.supply",
        "100",
        last_updated=now,
        unit_of_measurement="W",
    )
    built = SnapshotBuilder(base_config, states.get).build(now, None)
    assert built.payload["sensors"]["t_sup_hp"] is None
    assert built.payload["ages"]["t_sup_hp"] >= base_config["sensor_timeout_sec"] + 1
    assert built.core_health["t_sup_hp"].available is False


def test_snapshot_auxiliary_indoor_entities(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12, 0, 0)
    states = FakeStates()
    _set_standard_states(states, now)
    states.set("sensor.office", "20.5", last_updated=now)
    states.set("sensor.kitchen", "21.0", last_updated=now)
    states.set("sensor.attic", "19.0", last_updated=now)
    config = {
        **base_config,
        CONF_AUX_INDOOR_TEMP_1_ENTITY: "sensor.office",
        CONF_AUX_INDOOR_TEMP_2_ENTITY: "sensor.kitchen",
        CONF_AUX_INDOOR_TEMP_3_ENTITY: "sensor.attic",
    }
    built = SnapshotBuilder(config, states.get).build(now, None)
    assert built.payload["sensors"]["t_in_map"] == {
        "secondary_indoor": 21.5,
        "aux_indoor_1": 20.5,
        "aux_indoor_2": 21.0,
        "aux_indoor_3": 19.0,
    }
