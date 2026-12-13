"""DataUpdateCoordinator：串行轮询、快照发送、命令执行与看门狗驱动。

职责：
- 默认每 15 秒读取实体、构造快照、POST 到 Bridge API、严格解析响应。
- 每次响应最多处理一条命令；成功执行后才回传 ACK。
- 将连接失败、命令结果和看门狗状态汇入诊断数据。
- 请求超时短于轮询周期，避免请求堆积；会话复用并在卸载时关闭。

边界：
- 不做控制算法、不请求天气、不访问美的云。
- 不在安全兜底 episode 活跃时执行服务端正常命令。
- 不把 malformed JSON 当成功心跳，不把 climate 服务失败当作断联。

关键不变量：
- 一次轮询最多一次 snapshot POST 与最多一条命令。
- 协调器 update 方法不向 DataUpdateCoordinator 抛预期错误，使诊断实体在断联
  期间保持可用；所有失败都写入 BridgeData 并驱动看门狗计时。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .bridge_client import BridgeClient, snapshot_timeout_for_poll
from .command import CommandExecutor
from .const import (
    CONF_FORCE_OBSERVE,
    CONF_POLL_INTERVAL_SEC,
    DOMAIN,
    RUN_MODE_ACTIVE_CONTROL,
)
from .errors import BridgeError, ErrorKind
from .models import (
    CommandExecutionResult,
    CommandRecord,
    CoreSensorHealth,
    OutdoorCache,
    SafeEpisode,
)
from .protocol import BridgeResponse
from .snapshot import SnapshotBuild, SnapshotBuilder
from .watchdog import SafeWatchdog

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class BridgeData:
    """Coordinator read model consumed by diagnostic entities only."""

    state: str
    updated_at: datetime
    last_success_at: datetime | None
    last_poll_ok: bool | None
    last_error_kind: ErrorKind | None
    last_error_text: str | None
    server_fsm: str | None
    server_run_mode: str | None
    server_fsm_reason: str | None
    outdoor_cache: OutdoorCache | None
    episode: SafeEpisode | None
    last_command: CommandRecord | None
    last_applied_command_id: int | None
    core_health: dict[str, CoreSensorHealth]
    server_instance_id: str | None


class BridgeCoordinator(DataUpdateCoordinator[BridgeData]):
    """Single-flight bridge poller for one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        config: dict[str, Any],
        client: BridgeClient,
        snapshot_builder: SnapshotBuilder,
        watchdog: SafeWatchdog,
        executor: CommandExecutor,
    ) -> None:
        self.config = config
        self._client = client
        self._snapshot_builder = snapshot_builder
        self._watchdog = watchdog
        self._executor = executor
        self._lock = asyncio.Lock()
        self._unloading = False

        self._last_poll_ok: bool | None = None
        self._last_error_kind: ErrorKind | None = None
        self._last_error_text: str | None = None
        self._server_fsm: str | None = None
        self._server_run_mode: str | None = None
        self._server_fsm_reason: str | None = None
        self._outdoor_cache: OutdoorCache | None = None
        self._last_command: CommandRecord | None = None

        self._poll_interval_sec = int(config[CONF_POLL_INTERVAL_SEC])
        # 轮询超时必须严格小于周期；10 秒轮询仍保留 1 秒余量。
        self.request_timeout_sec = snapshot_timeout_for_poll(self._poll_interval_sec)
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} {entry.title}",
            config_entry=entry,
            update_interval=timedelta(seconds=self._poll_interval_sec),
        )

    def begin_unload(self) -> None:
        """Stop entering fallback/executing commands before platform teardown."""
        self._unloading = True

    def cancel_unload(self) -> None:
        """Resume normal polling if the platform unload failed."""
        self._unloading = False

    @property
    def force_observe(self) -> bool:
        """Whether the local hard override forbids every device write."""
        return bool(self.config.get(CONF_FORCE_OBSERVE, False))

    @property
    def writes_allowed(self) -> bool:
        """Whether writes are allowed by both the local override and server mode."""
        if self.force_observe:
            return False
        return self._server_run_mode == RUN_MODE_ACTIVE_CONTROL

    @property
    def effective_mode(self) -> str:
        """HA-side effective mode derived from the override and main program."""
        return "ACTIVE" if self.writes_allowed else "OBSERVE"

    @property
    def mode_reason(self) -> str:
        """Stable reason for the effective mode."""
        if self.force_observe:
            return "force_observe"
        if self._server_run_mode is None:
            return "unknown"
        if self._server_run_mode == RUN_MODE_ACTIVE_CONTROL:
            return "active_control"
        if self._server_run_mode == "DATA_COLLECTION":
            return "data_collection"
        return "unknown"

    def ha_status(self) -> dict[str, Any]:
        """Return the additive ``ha_status`` snapshot block.

        This is read-only metadata for the main program; it contains no token,
        URL, entity ID or HA credential.
        """
        last_success = self._watchdog.last_success_at
        return {
            "schema_version": 1,
            "force_observe": self.force_observe,
            "effective_mode": self.effective_mode,
            "writes_allowed": self.writes_allowed,
            "mode_reason": self.mode_reason,
            "server_run_mode": self._server_run_mode,
            "bridge_state": self._watchdog.state,
            "fallback_active": self._watchdog.episode_active,
            "last_success_at": (
                last_success.isoformat() if last_success is not None else None
            ),
        }

    async def async_initial_refresh(self) -> None:
        """Run the first poll after setup without delaying HA startup.

        The network poll is intentionally detached from ``async_setup_entry``;
        diagnostics stay unavailable until the first result arrives.
        """
        if self._unloading or self._shutdown_requested:
            return
        await self.async_refresh()

    @property
    def watchdog(self) -> SafeWatchdog:
        """Expose the watchdog for setup/unload/diagnostics."""
        return self._watchdog

    @property
    def executor(self) -> CommandExecutor:
        """Expose the executor for tests and diagnostics."""
        return self._executor

    async def _async_update_data(self) -> BridgeData:
        """One poll: read → snapshot → POST → watchdog → at most one command."""
        async with self._lock:
            now = dt_util.utcnow()
            snapshot: SnapshotBuild | None = None
            response: BridgeResponse | None = None
            heartbeat_success = False
            heartbeat_error: ErrorKind | None = None
            error_text: str | None = None

            try:
                snapshot = self._snapshot_builder.build(
                    now, self._watchdog.last_applied_command_id
                )
                payload = dict(snapshot.payload)
                payload["ha_status"] = self.ha_status()
                response = await self._client.async_post_snapshot(payload)
                heartbeat_success = True
                self._last_poll_ok = True
                self._last_error_kind = None
                self._last_error_text = None
                self._server_fsm = response.fsm_state
                self._server_run_mode = response.run_mode
                self._server_fsm_reason = response.fsm_reason
                # 只保留最近一次成功响应携带的天气缓存；旧缓存随 fetched_at
                # 老化，由看门狗按 weather_cache_max_age_sec 判断。
                self._outdoor_cache = response.outdoor
                if await self._watchdog.async_observe_server_instance(
                    response.server_instance_id, now
                ):
                    self._executor.reset_ack()
            except BridgeError as err:
                heartbeat_error = err.kind
                error_text = err.message
                self._record_failure(heartbeat_error, error_text)
                if heartbeat_error is ErrorKind.AUTH:
                    _LOGGER.error("桥接 Token 被拒绝，进入 CONFIG_ERROR；断联计时继续")
                    if (
                        self.config_entry is not None
                        and not self._shutdown_requested
                        and not self._unloading
                        and not self.hass.is_stopping
                    ):
                        self.config_entry.async_start_reauth_if_available(self.hass)
                elif heartbeat_error is ErrorKind.RATE_LIMIT:
                    _LOGGER.warning("桥接 API 限流，按轮询周期等待下一轮")
                elif heartbeat_error is ErrorKind.PROTOCOL:
                    _LOGGER.warning("桥接响应协议错误，按心跳失败处理：%s", err.message)
                else:
                    _LOGGER.debug(
                        "桥接心跳失败（%s）：%s", heartbeat_error.value, err.message
                    )
            except Exception as err:
                heartbeat_error = ErrorKind.INTERNAL
                error_text = type(err).__name__
                self._record_failure(heartbeat_error, error_text)
                _LOGGER.exception("桥接轮询出现未分类错误：%s", type(err).__name__)

            core_health: dict[str, CoreSensorHealth] = (
                snapshot.core_health if snapshot is not None else {}
            )
            climate_readable = (
                snapshot.climate_readable if snapshot is not None else False
            )
            if self._unloading or self._shutdown_requested:
                # Do not enter/leave fallback or write a target after unload.
                state = self._watchdog.state
            else:
                try:
                    state = await self._watchdog.async_evaluate(
                        now,
                        heartbeat_success=heartbeat_success,
                        heartbeat_error=heartbeat_error,
                        core_health=core_health,
                        climate_readable=climate_readable,
                        outdoor_cache=self._outdoor_cache,
                        fallback_outdoor_c=(
                            snapshot.fallback_outdoor_c
                            if snapshot is not None
                            else None
                        ),
                        reported_target_c=(
                            snapshot.reported_target_c if snapshot is not None else None
                        ),
                        allow_writes=self.writes_allowed,
                    )
                except Exception as err:
                    _LOGGER.exception("安全看门狗评估失败：%s", type(err).__name__)
                    state = self._watchdog.state
                    self._last_error_text = f"watchdog:{type(err).__name__}"
                    heartbeat_error = ErrorKind.INTERNAL

            if (
                not self._unloading
                and not self._shutdown_requested
                and heartbeat_success
                and response is not None
                and response.command is not None
            ):
                # Use the post-response clock: a slow request must not extend a
                # command past expires_at by the request duration.
                await self._handle_command(
                    response.command,
                    dt_util.utcnow(),
                    reported_target_c=(
                        snapshot.reported_target_c if snapshot is not None else None
                    ),
                    fsm_state=response.fsm_state,
                    run_mode=response.run_mode,
                )

            return BridgeData(
                state=state,
                updated_at=now,
                last_success_at=self._watchdog.last_success_at,
                last_poll_ok=self._last_poll_ok,
                last_error_kind=self._last_error_kind,
                last_error_text=self._last_error_text,
                server_fsm=self._server_fsm,
                server_run_mode=self._server_run_mode,
                server_fsm_reason=self._server_fsm_reason,
                outdoor_cache=self._outdoor_cache,
                episode=self._watchdog.episode,
                last_command=self._last_command,
                last_applied_command_id=self._watchdog.last_applied_command_id,
                core_health=core_health,
                server_instance_id=self._watchdog.server_instance_id,
            )

    def _record_failure(self, kind: ErrorKind, text: str) -> None:
        self._last_poll_ok = False
        self._last_error_kind = kind
        self._last_error_text = text

    async def _handle_command(
        self,
        command: Any,
        now: datetime,
        *,
        reported_target_c: float | None,
        fsm_state: str | None,
        run_mode: str | None,
    ) -> None:
        """Execute or suppress at most one server command for this response."""
        result: CommandExecutionResult
        try:
            if not self.writes_allowed:
                result = self._executor.suppress_for_mode(
                    command, self._server_run_mode or "UNKNOWN"
                )
            elif self._watchdog.episode_active:
                result = self._executor.suppress(command)
            else:
                result = await self._executor.async_execute(
                    command,
                    now,
                    reported_target_c=reported_target_c,
                    fsm_state=fsm_state,
                    run_mode=run_mode,
                )
        except Exception as err:
            _LOGGER.exception("命令处理出现未分类错误：%s", type(err).__name__)
            result = CommandExecutionResult(
                outcome="failed",
                command_id=getattr(command, "id", None),
                target_c=getattr(command, "target_temp_c", None),
                error=type(err).__name__,
            )
        self._last_command = CommandRecord(
            command_id=result.command_id,
            target_c=result.target_c,
            outcome=result.outcome,
            at=now,
            error=result.error,
        )
        if result.applied and result.command_id is not None:
            await self._watchdog.async_record_applied_command(result.command_id, now)
