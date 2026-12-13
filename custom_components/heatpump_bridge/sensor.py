"""桥接诊断 sensor 实体。

职责：
- 暴露桥接状态、最后成功心跳、最后命令、服务端 FSM、兜底室外温度与安全目标。
- 为所有用户可见名称/属性提供简体中文文本。

边界：
- 只读；不创建控制实体，不调用 climate/notify 服务。
- 不包含 Bridge Token、URL 或任何凭证。

关键不变量：
- 实体值来自 coordinator 的只读 BridgeData，不自行推导控制决策。
- 没有心跳/兜底/命令时返回 None（HA 显示 unknown），不伪造 0。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import BRIDGE_STATES, CONF_HEARTBEAT_TIMEOUT_SEC
from .coordinator import BridgeCoordinator
from .entity import HeatpumpBridgeEntity
from .models import CommandRecord, SafeEpisode


class BridgeStateSensor(HeatpumpBridgeEntity, SensorEntity):
    """``sensor.<bridge>_state``：CONNECTED / DISCONNECTED / ..."""

    _attr_translation_key = "bridge_state"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(BRIDGE_STATES)  # noqa: RUF012 - HA 要求实例 options 列表
    _attr_icon = "mdi:heat-pump"

    def __init__(self, coordinator: BridgeCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "state")

    @property
    def native_value(self) -> str | None:
        data = self.bridge_data
        return data.state if data is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.bridge_data
        if data is None:
            return {}
        episode: SafeEpisode | None = data.episode
        return {
            "reason": episode.detail if episode is not None else None,
            "last_error_kind": (
                data.last_error_kind.value if data.last_error_kind is not None else None
            ),
            "last_error": data.last_error_text,
            "server_run_mode": data.server_run_mode,
            "effective_mode": self.coordinator.effective_mode,
            "writes_allowed": self.coordinator.writes_allowed,
            "force_observe": self.coordinator.force_observe,
            "mode_reason": self.coordinator.mode_reason,
            "server_fsm": data.server_fsm,
            "server_fsm_reason": data.server_fsm_reason,
            "safe_fallback_active": bool(episode and episode.active),
        }


class LastHeartbeatSensor(HeatpumpBridgeEntity, SensorEntity):
    """``sensor.<bridge>_last_heartbeat``：最后成功心跳 UTC 时间。"""

    _attr_translation_key = "last_heartbeat"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-check-outline"

    def __init__(self, coordinator: BridgeCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "last_heartbeat")

    @property
    def native_value(self) -> datetime | None:
        data = self.bridge_data
        return data.last_success_at if data is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.bridge_data
        if data is None:
            return {}
        return {
            "last_poll_ok": data.last_poll_ok,
            "heartbeat_timeout_sec": self.coordinator.config[
                CONF_HEARTBEAT_TIMEOUT_SEC
            ],
        }


class LastCommandSensor(HeatpumpBridgeEntity, SensorEntity):
    """``sensor.<bridge>_last_command``：ID、目标与结果。"""

    _attr_translation_key = "last_command"
    _attr_icon = "mdi:console-line"

    def __init__(self, coordinator: BridgeCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "last_command")

    @property
    def _record(self) -> CommandRecord | None:
        data = self.bridge_data
        return data.last_command if data is not None else None

    @property
    def native_value(self) -> str | None:
        record = self._record
        return record.label if record is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        record = self._record
        if record is None:
            return {}
        return {
            "command_id": record.command_id,
            "target_c": record.target_c,
            "outcome": record.outcome,
            "error": record.error,
            "at": record.at.isoformat() if record.at is not None else None,
            "last_applied_command_id": (
                self.bridge_data.last_applied_command_id
                if self.bridge_data is not None
                else None
            ),
        }


class ServerFsmSensor(HeatpumpBridgeEntity, SensorEntity):
    """``sensor.<bridge>_server_fsm``：服务端最近一次成功响应中的 FSM。"""

    _attr_translation_key = "server_fsm"
    _attr_icon = "mdi:state-machine"

    def __init__(self, coordinator: BridgeCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "server_fsm")

    @property
    def native_value(self) -> str | None:
        data = self.bridge_data
        return data.server_fsm if data is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.bridge_data
        if data is None:
            return {}
        return {
            "run_mode": data.server_run_mode,
            "reason": data.server_fsm_reason,
        }


class EffectiveOutdoorSensor(HeatpumpBridgeEntity, SensorEntity):
    """``sensor.<bridge>_effective_outdoor``：安全兜底实际采用的室外温度。"""

    _attr_translation_key = "effective_outdoor"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_icon = "mdi:thermometer"

    def __init__(self, coordinator: BridgeCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "effective_outdoor")

    @property
    def _episode(self) -> SafeEpisode | None:
        data = self.bridge_data
        return data.episode if data is not None else None

    @property
    def native_value(self) -> float | None:
        episode = self._episode
        return episode.effective_outdoor_c if episode is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        episode = self._episode
        if episode is None:
            return {"source": None}
        return {
            "source": episode.outdoor_source,
            "episode_started_at": episode.started_at.isoformat(),
            "episode_active": episode.active,
        }


class SafeTargetSensor(HeatpumpBridgeEntity, SensorEntity):
    """``sensor.<bridge>_safe_target``：最近一次安全兜底目标水温。"""

    _attr_translation_key = "safe_target"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_icon = "mdi:thermometer-alert"

    def __init__(self, coordinator: BridgeCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "safe_target")

    @property
    def _episode(self) -> SafeEpisode | None:
        data = self.bridge_data
        return data.episode if data is not None else None

    @property
    def native_value(self) -> int | None:
        episode = self._episode
        return episode.safe_target_c if episode is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        episode = self._episode
        if episode is None:
            return {}
        return {
            "episode_active": episode.active,
            "command_applied": episode.command_applied,
            "command_error": episode.command_error,
            "baseline_target_c": episode.baseline_target_c,
            "curve_target_c": episode.curve_target_c,
            "outdoor_source": episode.outdoor_source,
            "reason_code": episode.reason_code,
        }


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create the six read-only diagnostic sensors for one bridge entry."""
    coordinator = entry.runtime_data.coordinator  # type: ignore[attribute-error]
    async_add_entities(
        [
            BridgeStateSensor(coordinator, entry),
            LastHeartbeatSensor(coordinator, entry),
            LastCommandSensor(coordinator, entry),
            ServerFsmSensor(coordinator, entry),
            EffectiveOutdoorSensor(coordinator, entry),
            SafeTargetSensor(coordinator, entry),
        ]
    )
