"""HA Store 适配器，用于安全 episode 与命令回执持久化。

职责：
- 用设计规定的 key ``heatpump_bridge.safe_fallback.<entry_id>`` 读写 JSON 状态。
- 向 SafeWatchdog 提供 ``EpisodeStore`` 接口；I/O 失败向上抛出，由看门狗告警并重试。

边界：
- 不解释业务字段；episode 序列化由 models.SafeEpisode 负责。
- 不保存 Bridge Token、HA Token 或任何网络凭证。
- 只在 HA 事件循环内被调用；Store 自己负责落盘线程/延迟写。

关键不变量：
- 写盘失败（磁盘满、只读、序列化失败）必须抛给看门狗，不能像 HA 基类
  ``Store`` 那样只记录日志后正常返回；否则安全 episode 的“重启不重复”失效。
- Store 文件仍然存在但没有可读内容时视为错误，留给看门狗告警；HA 已把损坏
  文件改名为 ``.corrupt.<time>`` 的情况由 HA 自身 critical issue 记录。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .const import STORE_KEY_TEMPLATE, STORE_VERSION


class BridgeStoreError(HomeAssistantError):
    """Persisted bridge state could not be written or read."""


class _StrictStore(Store[dict[str, Any]]):
    """HA Store that reports write failures instead of swallowing them.

    ``homeassistant.helpers.storage.Store._async_handle_write_data`` catches
    ``WriteError``/``SerializationError`` and only logs, so ``Store.async_save``
    returns success after a failed write. The watchdog depends on the exception
    to set ``persist_error``, keep the document dirty, and retry on the next
    poll. Raising a different ``HomeAssistantError`` from ``_async_write_data``
    bypasses that catch; this is the smallest supported seam in HA 2026.10.
    """

    async def _async_write_data(self, data: dict[str, Any]) -> None:
        try:
            await super()._async_write_data(data)
        except Exception as err:  # translate to a visible failure
            raise BridgeStoreError(f"无法写入桥接 Store: {type(err).__name__}") from err


class BridgeStore:
    """Thin wrapper around ``homeassistant.helpers.storage.Store``.

    Args:
        hass: Home Assistant 实例。
        entry_id: config entry ID；用于隔离多个（虽然设计为单实例）桥接配置。
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store: Store[dict[str, Any]] = _StrictStore(
            hass,
            STORE_VERSION,
            STORE_KEY_TEMPLATE.format(entry_id=entry_id),
            atomic_writes=True,
        )

    async def async_load(self) -> dict[str, Any] | None:
        """Return persisted document or None if absent.

        Raises:
            BridgeStoreError: Store 文件存在但没有可读内容。调用方必须把无法
                确认的持久化状态视为错误并告警，不能静默当成“没有 episode”。
        """
        data = await self._store.async_load()
        if data is not None:
            return data
        path = Path(self._store.path)
        if path.exists():
            raise BridgeStoreError("桥接 Store 存在但无法读取")
        return None

    async def async_save(self, data: dict[str, Any]) -> None:
        """Persist the document.

        Raises:
            BridgeStoreError: 写盘/序列化失败；看门狗会保留内存状态并重试。
        """
        await self._store.async_save(data)

    async def async_remove(self) -> None:
        """Delete the persisted bridge document when the entry is removed."""
        await self._store.async_remove()
