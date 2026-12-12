"""桥接诊断 binary_sensor 实体。

职责：
- ``server_connected``：最近一次轮询是否成功建立并解析 Bridge 心跳。
- ``safe_fallback_active``：当前是否处于安全兜底 episode。

边界：
- 只读；不触发/恢复兜底，不调用服务。
- 与 sensor 状态分离：传感器故障但心跳正常时 server_connected 仍可为 on。

关键不变量：
- 没有发生过任何轮询时两者都为 off，不推测在线。
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import BridgeCoordinator
from .entity import HeatpumpBridgeEntity


class ServerConnectedBinarySensor(HeatpumpBridgeEntity, BinarySensorEntity):
    """``binary_sensor.<bridge>_server_connected``：心跳可用性。"""

    _attr_translation_key = "server_connected"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_icon = "mdi:lan-connect"

    def __init__(self, coordinator: BridgeCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "server_connected")

    @property
    def is_on(self) -> bool:
        data = self.bridge_data
        return bool(data is not None and data.last_poll_ok is True)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.bridge_data
        if data is None:
            return {}
        return {
            "last_error_kind": (
                data.last_error_kind.value if data.last_error_kind is not None else None
            ),
            "last_error": data.last_error_text,
            "last_success_at": (
                data.last_success_at.isoformat()
                if data.last_success_at is not None
                else None
            ),
        }


class SafeFallbackActiveBinarySensor(HeatpumpBridgeEntity, BinarySensorEntity):
    """``binary_sensor.<bridge>_safe_fallback_active``：安全兜底是否活动。"""

    _attr_translation_key = "safe_fallback_active"
    _attr_device_class = BinarySensorDeviceClass.SAFETY
    _attr_icon = "mdi:shield-alert-outline"

    def __init__(self, coordinator: BridgeCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "safe_fallback_active")

    @property
    def is_on(self) -> bool:
        data = self.bridge_data
        return bool(data is not None and data.episode and data.episode.active)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.bridge_data
        if data is None or data.episode is None:
            return {}
        episode = data.episode
        return {
            "reason_code": episode.reason_code,
            "reason": episode.detail,
            "safe_target_c": episode.safe_target_c,
            "outdoor_source": episode.outdoor_source,
            "effective_outdoor_c": episode.effective_outdoor_c,
            "started_at": episode.started_at.isoformat(),
            "ended_at": episode.ended_at.isoformat() if episode.ended_at else None,
            "command_applied": episode.command_applied,
            "command_error": episode.command_error,
        }


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Create the two read-only diagnostic binary sensors for one bridge entry."""
    coordinator = entry.runtime_data.coordinator  # type: ignore[attribute-error]
    async_add_entities(
        [
            ServerConnectedBinarySensor(coordinator, entry),
            SafeFallbackActiveBinarySensor(coordinator, entry),
        ]
    )
