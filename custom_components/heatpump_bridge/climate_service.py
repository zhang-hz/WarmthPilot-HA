"""唯一允许的 climate 写操作封装。

职责：
- 只提供 ``climate.set_temperature``，固定 entity_id 与整数目标温度。
- 作为 CommandExecutor 与 SafeWatchdog 的共享服务入口，便于审计和测试白名单。

边界：
- 不提供/不暴露切换模式、开关机、风扇、化霜、水泵或任何美的自定义服务。
- 不重试、不钳位、不判断命令是否合法；调用方负责校验。
- 服务失败向上抛出，由命令执行器/看门狗记录，不触发看门狗递归。

关键不变量：
- 整个集成只有这个文件包含 ``climate.set_temperature`` 字符串。
"""

from __future__ import annotations

from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_conversion import TemperatureConverter


class ClimateTargetService:
    """Bound ``climate.set_temperature`` call for one configured entity."""

    def __init__(self, hass: HomeAssistant, entity_id: str) -> None:
        self._hass = hass
        self.entity_id = entity_id

    async def async_set_temperature(self, target_c: int) -> None:
        """Set the target supply temperature to an integer °C value.

        HA's climate service interprets ``temperature`` in the HA unit system,
        not in Celsius. The bridge contract and Go control service are always
        Celsius, so convert only when the HA instance is configured for a
        non-Celsius unit. Metric installs keep the integer value unchanged.

        Raises:
            HomeAssistantError / any service error: 由上层记录，不在此吞掉。
        """
        temperature: int | float = target_c
        ha_unit = self._hass.config.units.temperature_unit
        if ha_unit != UnitOfTemperature.CELSIUS:
            temperature = TemperatureConverter.convert(
                target_c, UnitOfTemperature.CELSIUS, ha_unit
            )
        await self._hass.services.async_call(
            "climate",
            "set_temperature",
            {
                "entity_id": self.entity_id,
                "temperature": temperature,
            },
            blocking=True,
        )
