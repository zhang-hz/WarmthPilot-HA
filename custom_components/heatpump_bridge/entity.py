"""诊断实体公共基类。

职责：
- 为一个 config entry 绑定唯一设备，并共享 coordinator 数据与唯一 ID 前缀。
- 所有实体都是诊断实体，不参与控制，不写设备。

边界：
- 不执行服务、不改变状态；只读 coordinator.data。
- 实体在断联期间保持可用，以便用户看到最后心跳/兜底状态。

关键不变量：
- 一个 entry 只创建一台设备；所有实体通过 DeviceInfo 关联到它。
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import BRIDGE_VERSION, DOMAIN
from .coordinator import BridgeCoordinator, BridgeData


class HeatpumpBridgeEntity(CoordinatorEntity[BridgeCoordinator]):
    """Base class for all read-only diagnostic entities."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: BridgeCoordinator,
        entry: ConfigEntry,
        key: str,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            manufacturer="WarmthPilot",
            model="热泵桥接",
            sw_version=BRIDGE_VERSION,
        )

    @property
    def available(self) -> bool:
        """Keep diagnostics visible while the bridge is offline or in fallback."""
        return self.coordinator.data is not None

    @property
    def bridge_data(self) -> BridgeData | None:
        """Current coordinator read model, or None before first poll."""
        return self.coordinator.data
