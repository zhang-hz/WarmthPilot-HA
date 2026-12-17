"""从 Home Assistant 实体状态构造 Bridge 快照。

职责：
- 读取配置实体，生成与 API 契约一致的 sensors/ages/observed_at 请求体。
- 为本地看门狗提供核心传感器原始健康度（未做 floor 的年龄）。
- 读取可选室外备用实体、第二室温和多个辅助室温。

边界：
- 不发送 HTTP、不执行命令、不判断安全兜底。
- 不修改数值语义、不补值、不平滑读数，只做温度单位到 °C 的换算；所有派生量由 Go 服务计算。
- 不发送 ``comp_active`` 或 ``t_out``；这些由服务端拥有。

关键不变量：
- unknown/unavailable/非数值/NaN/Inf → JSON null，且 ages 至少
  ``sensor_timeout_sec + 1``，不伪造 0。
- ``observed_at`` 是 UTC RFC3339；ages 是非负整数秒或 null。默认按 HA
  ``last_reported``（每次上报）而不是 ``last_updated``（仅状态变化）计算；
  开启 ``availability_freshness`` 后，可读实体直接上报 age=0，供米家等
  仅在变化时上报的传感器使用。
- 快照字段集合严格固定，包含 ``t_in_map``，不包含控制和天气派生字段。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .const import (
    AUX_INDOOR_TEMP_FIELDS,
    BRIDGE_VERSION,
    CONF_AVAILABILITY_FRESHNESS,
    CONF_CLIMATE_ENTITY,
    CONF_COMPRESSOR_FREQUENCY_ENTITY,
    CONF_COMPRESSOR_TARGET_FREQUENCY_ENTITY,
    CONF_FLOOR_SUPPLY_TEMP_ENTITY,
    CONF_FLOOR_RETURN_TEMP_ENTITY,
    CONF_INDOOR_TEMP_ENTITY,
    CONF_OUTDOOR_FALLBACK_ENTITY,
    CONF_RETURN_TEMP_ENTITY,
    CONF_SECONDARY_INDOOR_TEMP_ENTITY,
    CONF_SENSOR_TIMEOUT_SEC,
    CONF_SUPPLY_TEMP_ENTITY,
    CORE_SENSOR_FIELDS,
    MAX_T_IN_MAP_KEYS,
    SECONDARY_INDOOR_MAP_KEY,
    SENSOR_FIELD_COMP_FREQ_HZ,
    SENSOR_FIELD_COMP_TARGET_FREQ_HZ,
    SENSOR_FIELD_HP_MODE_REPORTED,
    SENSOR_FIELD_HP_TARGET_TEMP_REPORTED,
    SENSOR_FIELD_T_IN_MAP,
    SENSOR_FIELD_T_IN_PRIMARY,
    SENSOR_FIELD_T_RET_FH,
    SENSOR_FIELD_T_RET_HP,
    SENSOR_FIELD_T_SUP_FH,
    SENSOR_FIELD_T_SUP_HP,
    SNAPSHOT_AGE_FIELDS,
    SNAPSHOT_SENSOR_FIELDS,
    SNAPSHOT_SOURCE,
)
from .models import CoreSensorHealth
from .timeutil import age_seconds, ensure_utc, format_rfc3339


@dataclass(frozen=True)
class SnapshotBuild:
    """One poll's request payload plus local health inputs.

    ``payload`` 直接发送给服务端；其余字段只供协调器/看门狗使用，不进入请求。
    """

    payload: dict[str, Any]
    core_health: dict[str, CoreSensorHealth]
    climate_readable: bool
    reported_target_c: float | None
    fallback_outdoor_c: float | None


def _finite_number(value: Any) -> float | None:
    """Return a finite float for a state/attribute value, else None.

    Strings ``unknown``/``unavailable``/空串、布尔值、非数值和 NaN/Inf 都视为
    无效。数值 0 是合法值。
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or text.lower() in {"unknown", "unavailable", "none", "null"}:
            return None
        try:
            number = float(text)
        except ValueError:
            return None
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        return None
    if not math.isfinite(number):
        return None
    return number


def _temperature_to_celsius(value: float | None, unit: Any) -> float | None:
    """Convert a temperature entity value to Celsius for the bridge contract.

    The Go service and safety curve are Celsius-only. HA sensor states keep their
    own ``unit_of_measurement``; climate state attributes are displayed in the HA
    unit system. Both are converted here instead of sending unit-less numbers.
    A missing unit is assumed to already be Celsius; an unrecognized unit makes
    the value unusable rather than sending a wrong temperature.
    """
    if value is None:
        return None
    if unit is None or unit == "":
        return value
    normalized = str(unit).strip().lower()
    if normalized in {"°c", "c", "celsius"}:
        return value
    if normalized in {"°f", "f", "fahrenheit"}:
        return (value - 32.0) / 1.8
    if normalized in {"k", "kelvin"}:
        return value - 273.15
    return None


def _state_value(state: Any) -> Any:
    if state is None:
        return None
    return getattr(state, "state", None)


def _state_attributes(state: Any) -> Mapping[str, Any]:
    attributes = getattr(state, "attributes", None)
    if isinstance(attributes, Mapping):
        return attributes
    return {}


def _state_temperature_unit(state: Any) -> Any:
    return _state_attributes(state).get("unit_of_measurement")


def _aware_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value
    return None


def _state_last_updated(state: Any) -> datetime | None:
    """Return the instant the state last changed, if available.

    ``last_updated`` is used only to find when a sensor became unavailable or
    invalid; it is not a data-freshness timestamp because HA leaves it unchanged
    while the same value is reported repeatedly.
    """
    return _aware_datetime(getattr(state, "last_updated", None))


def _state_last_reported(state: Any) -> datetime | None:
    """Return the instant the state was last reported by its integration.

    HA 2024.4+ keeps ``last_updated`` at the last *change* and updates
    ``last_reported`` on every report, including reports of an unchanged value.
    Sensor freshness must use the latter: a supply/return sensor can legitimately
    hold the same 0.1°C value for longer than ``sensor_timeout_sec`` while still
    being polled every few seconds. Using ``last_updated`` would then produce a
    false SENSOR_FAULT/SAFE_FALLBACK and stale ages for the server.
    """
    return _aware_datetime(
        getattr(state, "last_reported", None)
    ) or _state_last_updated(state)


def build_t_in_map(rooms: Mapping[str, Any]) -> dict[str, float]:
    """Build the ``t_in_map`` object, dropping invalid values and capping keys.

    The config exposes one secondary and three auxiliary indoor entities; this
    helper keeps the contract's multi-room map shape and 20-key cap.
    """
    result: dict[str, float] = {}
    for key, value in rooms.items():
        if len(result) >= MAX_T_IN_MAP_KEYS:
            break
        number = _finite_number(value)
        if number is None:
            continue
        result[str(key)] = number
    return result


class SnapshotBuilder:
    """Build a contract-shaped snapshot from HA states.

    Args:
        config: 归一化后的 bridge 配置（必须有 entity id 与 sensor_timeout_sec）。
        state_getter: 通常为 ``hass.states.get``；返回对象需有 ``state``、
            ``attributes``、``last_updated`` 与 ``last_reported`` 属性。可注入
            fake 以便纯单元测试。
    """

    def __init__(
        self,
        config: Mapping[str, Any],
        state_getter: Callable[[str], Any | None],
        *,
        ha_temperature_unit: Any = "°C",
    ) -> None:
        self._config = config
        self._state_getter = state_getter
        self._sensor_timeout_sec = int(config[CONF_SENSOR_TIMEOUT_SEC])
        self._availability_freshness = bool(
            config.get(CONF_AVAILABILITY_FRESHNESS, False)
        )
        self._ha_temperature_unit = ha_temperature_unit

    def _invalid_age(self, state: Any, now: datetime) -> int:
        floor = self._sensor_timeout_sec + 1
        raw = age_seconds(now, _state_last_reported(state))
        if raw is None:
            return floor
        return max(floor, raw)

    def _freshness_age(self, state: Any, now: datetime) -> int | None:
        """Return the age sent to the server for an already-readable value.

        米家等集成只在数值变化时写 state，``last_reported`` 会长时间不前进。
        开启 ``availability_freshness`` 后，可读值直接视为新鲜（age=0），故障
        判断改由实体 ``unavailable``/``unknown``/非数值承担；默认仍按
        ``last_reported`` 计算。不可用值走 ``_invalid_age``，不经过这里。
        """
        if self._availability_freshness:
            return 0
        return age_seconds(now, _state_last_reported(state))

    def _value_state(self, entity_id: str | None) -> tuple[float | None, Any]:
        state = self._state_getter(entity_id) if entity_id else None
        return _finite_number(_state_value(state)), state

    def _temperature_value(
        self, entity_id: str, now: datetime
    ) -> tuple[float | None, int | None]:
        """Return (value, age) with unavailable values floored as per contract."""
        value, state = self._value_state(entity_id)
        value = _temperature_to_celsius(value, _state_temperature_unit(state))
        if value is None:
            return None, self._invalid_age(state, now)
        return value, self._freshness_age(state, now)

    def _numeric_value(
        self, entity_id: str, now: datetime
    ) -> tuple[float | None, int | None]:
        """Return a unit-less numeric sensor value and its last-reported age."""
        value, state = self._value_state(entity_id)
        if value is None:
            return None, self._invalid_age(state, now)
        return value, self._freshness_age(state, now)

    def _climate_fields(
        self, now: datetime
    ) -> tuple[float | None, str | None, int | None, int | None, bool]:
        state = self._state_getter(self._config[CONF_CLIMATE_ENTITY])
        raw_mode = _state_value(state)
        mode: str | None = None
        if isinstance(raw_mode, str):
            normalized = raw_mode.strip()
            if normalized and normalized.lower() not in {
                "unknown",
                "unavailable",
                "none",
                "null",
            }:
                mode = normalized
        if mode is None:
            # climate 实体 unavailable/unknown：不做属性回退，避免把旧属性伪装成
            # 新鲜云端目标/模式；两者都按不可用处理。
            return (
                None,
                None,
                self._invalid_age(state, now),
                self._invalid_age(state, now),
                False,
            )
        attributes = _state_attributes(state)
        target: float | None = None
        for attribute in ("temperature", "target_temp"):
            target = _finite_number(attributes.get(attribute))
            if target is not None:
                break
        target = _temperature_to_celsius(target, self._ha_temperature_unit)
        entity_age = self._freshness_age(state, now)
        if target is None:
            target_age = self._invalid_age(state, now)
        else:
            target_age = entity_age
        mode_age = entity_age
        readable = target is not None
        return target, mode, target_age, mode_age, readable

    def _indoor_map(self) -> dict[str, float]:
        rooms: dict[str, float] = {}
        optional_entities = (
            (CONF_SECONDARY_INDOOR_TEMP_ENTITY, SECONDARY_INDOOR_MAP_KEY),
            *AUX_INDOOR_TEMP_FIELDS,
        )
        for field, key in optional_entities:
            entity_id = self._config.get(field)
            if not entity_id:
                continue
            value, state = self._value_state(entity_id)
            value = _temperature_to_celsius(value, _state_temperature_unit(state))
            if value is not None:
                rooms[key] = value
        return build_t_in_map(rooms)

    def build(
        self, now: datetime, last_applied_command_id: int | None
    ) -> SnapshotBuild:
        """Build one snapshot.

        Args:
            now: 采集时刻，必须是 aware datetime；内部转换为 UTC。
            last_applied_command_id: 最近一次成功执行的命令 ID，没有则 None。
        """
        now_utc = ensure_utc(now)
        sensors: dict[str, Any] = {}
        ages: dict[str, int | None] = {}

        temperature_entities = {
            SENSOR_FIELD_T_SUP_HP: self._config[CONF_SUPPLY_TEMP_ENTITY],
            SENSOR_FIELD_T_SUP_FH: self._config[CONF_FLOOR_SUPPLY_TEMP_ENTITY],
            SENSOR_FIELD_T_RET_HP: self._config[CONF_RETURN_TEMP_ENTITY],
            SENSOR_FIELD_T_RET_FH: self._config[CONF_FLOOR_RETURN_TEMP_ENTITY],
            SENSOR_FIELD_T_IN_PRIMARY: self._config[CONF_INDOOR_TEMP_ENTITY],
        }
        for field, entity_id in temperature_entities.items():
            value, age = self._temperature_value(entity_id, now_utc)
            sensors[field] = value
            ages[field] = age

        for field, entity_id in (
            (SENSOR_FIELD_COMP_FREQ_HZ, self._config[CONF_COMPRESSOR_FREQUENCY_ENTITY]),
            (
                SENSOR_FIELD_COMP_TARGET_FREQ_HZ,
                self._config[CONF_COMPRESSOR_TARGET_FREQUENCY_ENTITY],
            ),
        ):
            value, age = self._numeric_value(entity_id, now_utc)
            sensors[field] = value
            ages[field] = age

        target, mode, target_age, mode_age, readable = self._climate_fields(now_utc)
        sensors[SENSOR_FIELD_HP_TARGET_TEMP_REPORTED] = target
        sensors[SENSOR_FIELD_HP_MODE_REPORTED] = mode
        ages[SENSOR_FIELD_HP_TARGET_TEMP_REPORTED] = target_age
        ages[SENSOR_FIELD_HP_MODE_REPORTED] = mode_age

        sensors[SENSOR_FIELD_T_IN_MAP] = self._indoor_map()

        # 保证字段集合与顺序严格符合契约，即使实现细节调整。
        ordered_sensors = {field: sensors[field] for field in SNAPSHOT_SENSOR_FIELDS}
        ordered_ages = {field: ages[field] for field in SNAPSHOT_AGE_FIELDS}

        core_health: dict[str, CoreSensorHealth] = {}
        for field in CORE_SENSOR_FIELDS:
            entity_id = temperature_entities[field]
            state = self._state_getter(entity_id)
            value = _temperature_to_celsius(
                _finite_number(_state_value(state)), _state_temperature_unit(state)
            )
            available = value is not None
            core_health[field] = CoreSensorHealth(
                available=available,
                age_sec=(
                    self._freshness_age(state, now_utc)
                    if available
                    else age_seconds(now_utc, _state_last_reported(state))
                ),
                changed_at=_state_last_updated(state),
            )

        fallback_value, fallback_state = self._value_state(
            self._config.get(CONF_OUTDOOR_FALLBACK_ENTITY)
        )
        fallback_value = _temperature_to_celsius(
            fallback_value, _state_temperature_unit(fallback_state)
        )
        applied_id = (
            last_applied_command_id
            if isinstance(last_applied_command_id, int)
            and not isinstance(last_applied_command_id, bool)
            and last_applied_command_id >= 0
            else None
        )
        payload: dict[str, Any] = {
            "observed_at": format_rfc3339(now_utc),
            "source": SNAPSHOT_SOURCE,
            "bridge_version": BRIDGE_VERSION,
            "sensors": ordered_sensors,
            "ages": ordered_ages,
            "last_applied_command_id": applied_id,
        }
        return SnapshotBuild(
            payload=payload,
            core_health=core_health,
            climate_readable=readable,
            reported_target_c=target,
            fallback_outdoor_c=fallback_value,
        )
