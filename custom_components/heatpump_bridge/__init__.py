"""WarmthPilot HA 桥接集成入口。

职责：
- 校验 config entry、创建会话/客户端/Store/看门狗/协调器与诊断平台。
- 协调 options reload、初始刷新、卸载清理（轮询、Store flush、会话 detach）。
- 在首次轮询前恢复持久化 episode；网络失败不阻止 entry 加载，状态显示离线。

边界：
- 不包含控制算法、不访问美的云、不请求天气。
- 除 climate_service.ClimateTargetService 外不调用任何控制服务。
- 不向服务端发送 HA Token 或 Bridge Token 之外的凭证。

关键不变量：
- 同一 config entry 只创建一个协调器与一台设备。
- 卸载后定时器停止、HTTP 会话 detach、Store 脏数据尽力落盘。
- 配置非法时拒绝加载（ConfigEntryError），不以默认值掩盖。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.util import dt as dt_util

from .bridge_client import BridgeClient, snapshot_timeout_for_poll
from .climate_service import ClimateTargetService
from .command import CommandExecutor
from .const import (
    CONF_BRIDGE_TOKEN,
    CONF_CLIMATE_ENTITY,
    CONF_NOTIFY_SERVICE,
    CONF_POLL_INTERVAL_SEC,
    CONF_SERVER_URL,
    DOMAIN,
    PERSISTENT_NOTIFICATION_PREFIX,
)
from .coordinator import BridgeCoordinator
from .notifier import BridgeNotifier
from .snapshot import SnapshotBuilder
from .store import BridgeStore
from .validation import ConfigValidationError, validate_config
from .watchdog import SafeWatchdog

_LOGGER = logging.getLogger(__name__)

PLATFORMS: tuple[Platform, ...] = (Platform.SENSOR, Platform.BINARY_SENSOR)
# In-process only: an entry reload (options update) must not reset the
# continuous-outage timer; a full HA process restart must. The entry ID maps to
# (stashed_at, watchdog_started_at) and expires so a later re-enable does not
# count unrelated downtime.
RESUME_DATA_KEY = f"{DOMAIN}_resume_state"
RESUME_MAX_AGE = timedelta(seconds=120)


def _resume_stash(hass: HomeAssistant) -> dict[str, tuple[datetime, datetime]]:
    """Return the in-process reload stash for watchdog epoch continuation."""
    stash = hass.data.setdefault(RESUME_DATA_KEY, {})
    return stash


@dataclass
class BridgeRuntime:
    """Objects owned by one loaded config entry."""

    client: BridgeClient
    store: BridgeStore
    watchdog: SafeWatchdog
    coordinator: BridgeCoordinator
    executor: CommandExecutor
    notifier: BridgeNotifier
    climate_service: ClimateTargetService


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one bridge config entry.

    Network/protocol failure on the first poll does not abort setup: the watchdog
    and diagnostics represent DISCONNECTED/CONFIG_ERROR and continue retrying on
    the normal poll interval. Invalid persisted config does abort.
    """
    config: dict[str, object]
    try:
        config = validate_config({**entry.data, **entry.options})
    except ConfigValidationError as err:
        _LOGGER.error("桥接配置非法（%s: %s），拒绝加载 entry", err.field, err.code)
        raise ConfigEntryError(f"桥接配置非法: {err.field}:{err.code}") from err

    # HA 在 HA 停止/entry 卸载时会 detach 该会话；BridgeClient 卸载时也会
    # detach。绝不能 close：那会关闭 HA 共享的 connector 并波及其他集成。
    session = async_create_clientsession(hass)
    client = BridgeClient(
        base_url=str(config[CONF_SERVER_URL]),
        token=str(entry.data[CONF_BRIDGE_TOKEN]),
        session=session,
        timeout_sec=snapshot_timeout_for_poll(int(config[CONF_POLL_INTERVAL_SEC])),
        owns_session=True,
    )
    climate_service = ClimateTargetService(hass, str(config[CONF_CLIMATE_ENTITY]))
    notifier = BridgeNotifier(
        hass,
        entry.entry_id,
        config.get(CONF_NOTIFY_SERVICE),  # type: ignore[arg-type]
    )
    store = BridgeStore(hass, entry.entry_id)

    try:
        watchdog = SafeWatchdog(
            config,
            store=store,
            service_caller=climate_service.async_set_temperature,
            notifier=notifier,
            notification_id=notifier.notification_id,
        )
        now = dt_util.utcnow()
        resume_started_at: datetime | None = None
        stashed = _resume_stash(hass).pop(entry.entry_id, None)
        if stashed is not None:
            stashed_at, started_at = stashed
            if now - stashed_at <= RESUME_MAX_AGE:
                resume_started_at = started_at
        # 先恢复 Store episode，再启动第一个轮询；重启不会重复下发安全命令。
        await watchdog.async_initialize(now, started_at=resume_started_at)

        executor = CommandExecutor(
            config,
            last_applied_command_id=watchdog.last_applied_command_id,
            service_caller=climate_service.async_set_temperature,
        )
        snapshot_builder = SnapshotBuilder(
            config,
            hass.states.get,
            ha_temperature_unit=hass.config.units.temperature_unit,
        )
        coordinator = BridgeCoordinator(
            hass,
            entry,
            config=config,  # type: ignore[arg-type]
            client=client,
            snapshot_builder=snapshot_builder,
            watchdog=watchdog,
            executor=executor,
        )
    except Exception:
        await client.async_close()
        raise

    runtime = BridgeRuntime(
        client=client,
        store=store,
        watchdog=watchdog,
        coordinator=coordinator,
        executor=executor,
        notifier=notifier,
        climate_service=climate_service,
    )
    entry.runtime_data = runtime  # type: ignore[assignment]

    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        entry.runtime_data = None  # type: ignore[assignment]
        await coordinator.async_shutdown()
        await client.async_close()
        raise

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    # Never hold up HA startup on the first bridge POST. The coordinator owns
    # retries/backoff via its update interval; diagnostics become available
    # after the background poll completes.
    hass.async_create_task(
        coordinator.async_initial_refresh(),
        f"{DOMAIN} initial refresh {entry.entry_id}",
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload platforms, stop polling, flush Store and detach the session."""
    # Set the gate before platform teardown so an in-flight poll cannot execute a
    # command or enter fallback after the entry has started unloading.
    runtime: BridgeRuntime | None = getattr(entry, "runtime_data", None)
    if runtime is not None:
        runtime.coordinator.begin_unload()
    try:
        unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    except Exception:
        if runtime is not None:
            runtime.coordinator.cancel_unload()
        raise
    if not unload_ok:
        if runtime is not None:
            runtime.coordinator.cancel_unload()
        return False

    # HA 删除 runtime_data 后 repeated unload / teardown 不应抛 AttributeError。
    if runtime is not None:
        started_at = runtime.watchdog.started_at
        if started_at is not None:
            _resume_stash(hass)[entry.entry_id] = (dt_util.utcnow(), started_at)
        await runtime.coordinator.async_shutdown()
        try:
            await runtime.watchdog.async_flush(dt_util.utcnow())
        except Exception:  # noqa: BLE001 - 卸载清理不能因 Store 失败而崩溃
            _LOGGER.warning("卸载时安全 episode Store 刷新失败")
        await runtime.client.async_close()
        entry.runtime_data = None  # type: ignore[assignment]
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drop in-process reload state and persisted episode when removed."""
    _resume_stash(hass).pop(entry.entry_id, None)
    try:
        await BridgeStore(hass, entry.entry_id).async_remove()
    except Exception:  # noqa: BLE001 - 删除清理失败不能阻塞 entry 移除
        _LOGGER.warning("删除桥接 Store 失败")
    persistent_notification.async_dismiss(
        hass, f"{PERSISTENT_NOTIFICATION_PREFIX}_{entry.entry_id}"
    )


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry after options change; device/entity IDs stay stable."""
    await hass.config_entries.async_reload(entry.entry_id)
