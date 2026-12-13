"""本地断联/传感器故障安全看门狗（episode 状态机）。

职责：
- 每轮轮询后评估心跳超时与三个核心传感器故障，进入/退出安全兜底 episode。
- 每个 episode 只下发一次安全目标；失败不重试；通知只发一次。
- 通过 HA Store 持久化 episode、目标、原因、通知状态和最后已应用命令 ID。
- 恢复后不恢复断联前目标，交由服务端重新下发。

边界：
- 不发送快照、不执行服务端正常命令；这些由 coordinator.py 负责。
- 不调用除注入的 ``service_caller`` 之外的任何服务；调用方只绑定
  ``climate.set_temperature``。
- 不请求天气；室外来源由 safe_curve.select_effective_outdoor 选择。
- 不依赖 Home Assistant；Store/通知/服务调用均通过协议注入，便于纯逻辑测试。

关键不变量：
- 一个 active episode 内最多调用一次安全目标服务；HA 重启恢复 active episode 后
  不会再次调用。
- 恢复必须同时满足：本轮成功心跳、三个核心传感器新鲜、climate 模式/目标可读。
- 非核心输入（comp_freq_hz、floor return）缺失不会单独触发安全兜底。
- 安全命令失败仍保持 SAFE_FALLBACK 告警，不进入快速重试。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any, Protocol

from .const import (
    CONF_DEFAULT_OUTDOOR_C,
    CONF_HEARTBEAT_TIMEOUT_SEC,
    CONF_MAX_TARGET_C,
    CONF_MIN_TARGET_C,
    CONF_SAFE_CURVE,
    CONF_SENSOR_TIMEOUT_SEC,
    CONF_WEATHER_CACHE_MAX_AGE_SEC,
    CORE_SENSOR_FIELDS,
    FALLBACK_ERROR_BASELINE_UNAVAILABLE,
    FALLBACK_ERROR_STEP_BOUNDS_UNREACHABLE,
    FALLBACK_ERROR_STEP_INVARIANT,
    FALLBACK_REASON_HEARTBEAT,
    FALLBACK_REASON_SENSOR,
    STATE_CONFIG_ERROR,
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    STATE_SAFE_FALLBACK,
    STATE_SENSOR_FAULT,
    STORE_VERSION,
)
from .errors import ErrorKind
from .models import CoreSensorHealth, OutdoorCache, SafeEpisode
from .safe_curve import (
    SafeCurve,
    select_effective_outdoor,
    select_safe_fallback_command,
)
from .timeutil import (
    TimeFormatError,
    age_seconds,
    ensure_utc,
    format_rfc3339,
    parse_rfc3339,
)

_LOGGER = logging.getLogger(__name__)

SafeTargetCaller = Callable[[int], Awaitable[None]]


class EpisodeStore(Protocol):
    """Minimal HA Store interface used by the watchdog (injectable in tests)."""

    async def async_load(self) -> dict[str, Any] | None:
        """Return previously persisted state, or None."""

    async def async_save(self, data: dict[str, Any]) -> None:
        """Persist state; raise on failure so the watchdog can retry later."""


class WatchdogNotifier(Protocol):
    """Notification boundary for safe fallback enter/exit/restore."""

    notification_id: str
    has_notify_service: bool

    async def async_create_notification(self, episode: SafeEpisode) -> None:
        """Create/update the persistent notification for an active episode."""

    async def async_restore_notification(self, episode: SafeEpisode) -> None:
        """Re-create the persistent notification after HA restart (no mobile notify)."""

    async def async_dismiss_notification(self, episode: SafeEpisode) -> None:
        """Dismiss/resolve the persistent notification when the episode ends."""

    async def async_send_notify(self, episode: SafeEpisode) -> str | None:
        """Call the optional notify service once on entry; return an error or None."""

    async def async_send_exit_notify(self, episode: SafeEpisode) -> str | None:
        """Call the optional notify service once on exit; return an error or None."""


class SafeWatchdog:
    """Safety episode state machine and persistence owner.

    Args:
        config: 归一化配置（安全字段 + 可选 connection 字段）。
        store: HA Store 适配器或测试用内存实现。
        service_caller: 仅允许设置目标水温的异步回调。
        notifier: persistent_notification / notify 适配器。
        notification_id: 稳定通知 ID，通常按 config entry 生成。
    """

    def __init__(
        self,
        config: Mapping[str, Any],
        *,
        store: EpisodeStore,
        service_caller: SafeTargetCaller,
        notifier: WatchdogNotifier,
        notification_id: str,
    ) -> None:
        self._store = store
        self._service_caller = service_caller
        self._notifier = notifier
        self._notification_id = notification_id

        self._heartbeat_timeout_sec = int(config[CONF_HEARTBEAT_TIMEOUT_SEC])
        self._sensor_timeout_sec = int(config[CONF_SENSOR_TIMEOUT_SEC])
        self._min_target_c = int(config[CONF_MIN_TARGET_C])
        self._max_target_c = int(config[CONF_MAX_TARGET_C])
        self._default_outdoor_c = float(config[CONF_DEFAULT_OUTDOOR_C])
        self._weather_cache_max_age_sec = int(config[CONF_WEATHER_CACHE_MAX_AGE_SEC])
        self._curve = SafeCurve(config[CONF_SAFE_CURVE])

        self._state: str = STATE_DISCONNECTED
        self._started_at: datetime | None = None
        self._last_success_at: datetime | None = None
        self._last_heartbeat_ok: bool | None = None
        self._last_error_kind: ErrorKind | None = None
        self._config_error = False

        self._episode: SafeEpisode | None = None
        self._last_applied_command_id: int | None = None
        self._server_instance_id: str | None = None
        self._core_invalid_since: dict[str, datetime] = {}

        self._store_dirty = False
        self._persist_error: str | None = None

    # ------------------------------------------------------------------ read API

    @property
    def state(self) -> str:
        """Current bridge diagnostic state (one of ``BRIDGE_STATES``)."""
        return self._state

    @property
    def episode(self) -> SafeEpisode | None:
        """Active episode, or the most recently ended one for diagnostics."""
        return self._episode

    @property
    def episode_active(self) -> bool:
        """Whether a safe fallback episode is currently active."""
        return self._episode is not None and self._episode.active

    @property
    def started_at(self) -> datetime | None:
        """Watchdog epoch used for continuous-outage accounting."""
        return self._started_at

    @property
    def last_success_at(self) -> datetime | None:
        """Last successful heartbeat time observed in this process."""
        return self._last_success_at

    @property
    def last_heartbeat_ok(self) -> bool | None:
        """Result of the most recent poll (None before the first poll)."""
        return self._last_heartbeat_ok

    @property
    def last_error_kind(self) -> ErrorKind | None:
        """Most recent heartbeat failure class, or None after success."""
        return self._last_error_kind

    @property
    def config_error(self) -> bool:
        """True after an auth failure until the next successful heartbeat."""
        return self._config_error

    @property
    def last_applied_command_id(self) -> int | None:
        """Persisted command ID to echo in the next snapshot."""
        return self._last_applied_command_id

    @property
    def server_instance_id(self) -> str | None:
        """Server process identifier associated with the ACK state."""
        return self._server_instance_id

    @property
    def persist_error(self) -> str | None:
        """Last Store write error (no secrets), for diagnostics."""
        return self._persist_error

    @property
    def last_episode_outdoor(self) -> tuple[float | None, str | None]:
        """Effective outdoor value/source of the most recent episode."""
        if self._episode is None:
            return (None, None)
        return (self._episode.effective_outdoor_c, self._episode.outdoor_source)

    # ------------------------------------------------------------- persistence

    def _store_document(self, now: datetime) -> dict[str, Any]:
        return {
            "version": STORE_VERSION,
            "updated_at": format_rfc3339(now),
            "last_success_at": (
                format_rfc3339(self._last_success_at)
                if self._last_success_at is not None
                else None
            ),
            "last_applied_command_id": self._last_applied_command_id,
            "server_instance_id": self._server_instance_id,
            "episode": self._episode.to_dict() if self._episode is not None else None,
        }

    async def _persist(self, now: datetime) -> None:
        """Best-effort persist; failure keeps memory state and marks dirty."""
        self._store_dirty = True
        try:
            await self._store.async_save(self._store_document(now))
        except Exception as err:  # noqa: BLE001 - Store 失败必须告警并重试
            self._persist_error = type(err).__name__
            _LOGGER.warning(
                "安全 episode 持久化失败，将在下一轮重试：%s", type(err).__name__
            )
            return
        self._store_dirty = False
        self._persist_error = None

    async def async_flush(self, now: datetime) -> None:
        """Flush a dirty Store document, e.g. during unload. Errors are logged."""
        if self._store_dirty:
            await self._persist(now)

    @staticmethod
    def _valid_command_id(value: Any) -> int | None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    async def async_initialize(
        self, now: datetime, *, started_at: datetime | None = None
    ) -> None:
        """Load persisted episode/ACK state before the first poll.

        这是重启安全语义的关键路径：若 Store 显示 episode active，立即恢复
        SAFE_FALLBACK、重建 persistent notification，但不重新下发安全目标。

        ``started_at`` 仅供同一 HA 进程内的 entry reload 续接断联计时；HA 进程
        重启时必须传 None，让停机期间不计入连续断联。
        """
        now_utc = ensure_utc(now)
        self._started_at = ensure_utc(started_at) if started_at is not None else now_utc
        persisted: dict[str, Any] | None = None
        try:
            persisted = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 - 读取失败不能静默覆盖未知状态
            self._persist_error = type(err).__name__
            _LOGGER.error("读取安全 episode Store 失败：%s", type(err).__name__)

        if isinstance(persisted, dict):
            self._last_applied_command_id = self._valid_command_id(
                persisted.get("last_applied_command_id")
            )
            raw_instance = persisted.get("server_instance_id")
            if isinstance(raw_instance, str) and raw_instance:
                self._server_instance_id = raw_instance
            raw_success = persisted.get("last_success_at")
            if raw_success is not None:
                try:
                    self._last_success_at = parse_rfc3339(raw_success)
                except TimeFormatError:
                    _LOGGER.warning("Store 中 last_success_at 非法，已忽略")
            raw_episode = persisted.get("episode")
            if raw_episode is not None:
                episode = SafeEpisode.from_dict(raw_episode)
                if episode is None:
                    _LOGGER.warning("Store 中安全 episode 无法解析，已忽略")
                else:
                    self._episode = episode
                    if episode.active:
                        self._state = STATE_SAFE_FALLBACK
                        _LOGGER.warning(
                            "已恢复活动安全 episode（原因 %s），不重复下发安全目标",
                            episode.reason_code,
                        )
                        try:
                            await self._notifier.async_restore_notification(episode)
                        except Exception as err:  # noqa: BLE001 - 通知失败不改变安全状态
                            _LOGGER.warning(
                                "恢复 persistent notification 失败：%s",
                                type(err).__name__,
                            )
                    else:
                        _LOGGER.info(
                            "已恢复最近一次安全 episode 历史（目标 %s°C）",
                            episode.safe_target_c,
                        )

        if self._state != STATE_SAFE_FALLBACK:
            self._state = STATE_DISCONNECTED
        self._last_heartbeat_ok = None

    async def async_observe_server_instance(
        self, server_instance_id: str | None, now: datetime
    ) -> bool:
        """Persist the server epoch and reset ACK state when it changes.

        Returns True when a new epoch invalidated the stored command ID; the
        coordinator must reset its CommandExecutor too. An old Store document
        without an epoch (upgrade) is treated as unknown and also resets, because
        it cannot prove the ACK ID belongs to the current server process.
        """
        if not isinstance(server_instance_id, str) or not server_instance_id:
            return False
        if self._server_instance_id == server_instance_id:
            return False
        self._server_instance_id = server_instance_id
        self._last_applied_command_id = None
        await self._persist(now)
        # Any epoch change invalidates both the persisted ACK and the executor's
        # in-memory failed-ID set; always let the coordinator reset it.
        return True

    async def async_record_applied_command(
        self, command_id: int, now: datetime
    ) -> None:
        """Persist the last successfully applied server command ID."""
        value = self._valid_command_id(command_id)
        if value is None:
            return
        self._last_applied_command_id = value
        await self._persist(now)

    # --------------------------------------------------------------- evaluation

    def _set_state(self, new_state: str, reason: str) -> None:
        if new_state == self._state:
            return
        old_state = self._state
        self._state = new_state
        _LOGGER.info("桥接状态 %s -> %s：%s", old_state, new_state, reason)

    def _core_status(
        self,
        now: datetime,
        core_health: Mapping[str, CoreSensorHealth],
    ) -> tuple[list[str], list[str], bool]:
        """Return (fault_fields, currently_invalid_fields, all_fresh)."""
        faults: list[str] = []
        invalid_now: list[str] = []
        fresh = True
        for field in CORE_SENSOR_FIELDS:
            health = core_health.get(field)
            if health is None or not health.available:
                invalid_now.append(field)
                fresh = False
                changed_at = health.changed_at if health is not None else None
                candidates = [now]
                if changed_at is not None:
                    candidates.append(ensure_utc(changed_at))
                previous = self._core_invalid_since.get(field)
                if previous is not None:
                    candidates.append(previous)
                # 取最早时间，避免实体重复写 unknown/unavailable 时刷新
                # last_updated 把“连续不可用”计时不断重置。
                since = min(candidates)
                self._core_invalid_since[field] = since
                duration = age_seconds(now, since) or 0
                if duration > self._sensor_timeout_sec:
                    faults.append(field)
                continue
            self._core_invalid_since.pop(field, None)
            if health.age_sec is None:
                # 可用但没有可信上报时间：不能证明“新鲜”，不用于恢复判断，
                # 但也不单凭这一点触发安全曲线（可能只是实体缺少 last_reported）。
                fresh = False
                continue
            if health.age_sec > self._sensor_timeout_sec:
                faults.append(field)
                fresh = False
        return faults, invalid_now, fresh

    def _heartbeat_age(self, now: datetime) -> int:
        # 只统计本次 HA 进程/entry 生命周期内的连续断联；同一进程内的 entry
        # reload 通过显式 started_at 续接。HA 停机期间看门狗并未运行，若把
        # Store 中数小时前的 last_success_at 当作锚点，HA 刚启动时一次正常但
        # 缓慢的首轮请求就会立即触发 SAFE_FALLBACK 并写设备；这不是“持续超过
        # 阈值”。last_success_at 仍保留用于诊断。
        anchor = self._started_at
        if self._last_success_at is not None and (
            anchor is None or self._last_success_at > anchor
        ):
            anchor = self._last_success_at
        if anchor is None:
            anchor = now
        return age_seconds(now, anchor) or 0

    def _record_heartbeat(
        self,
        now: datetime,
        *,
        success: bool,
        error_kind: ErrorKind | None,
    ) -> None:
        self._last_heartbeat_ok = success
        if success:
            self._last_success_at = now
            self._last_error_kind = None
            self._config_error = False
            return
        if error_kind is not None:
            self._last_error_kind = error_kind
        if error_kind is ErrorKind.AUTH:
            self._config_error = True

    async def async_evaluate(
        self,
        now: datetime,
        *,
        heartbeat_success: bool,
        heartbeat_error: ErrorKind | None,
        core_health: Mapping[str, CoreSensorHealth],
        climate_readable: bool,
        outdoor_cache: OutdoorCache | None,
        fallback_outdoor_c: float | None,
        reported_target_c: float | None,
        allow_writes: bool = True,
    ) -> str:
        """Evaluate one poll and drive the episode state machine.

        Returns the new diagnostic state. Expected action failures (service or
        Store) are logged and do not raise; they never turn a failed service call
        into a successful ACK or trigger watchdog recursion.
        """
        now_utc = ensure_utc(now)
        if self._started_at is None:
            self._started_at = now_utc
        self._record_heartbeat(
            now_utc, success=heartbeat_success, error_kind=heartbeat_error
        )

        if self._store_dirty:
            await self._persist(now_utc)

        faults, invalid_now, all_core_fresh = self._core_status(now_utc, core_health)
        heartbeat_age = self._heartbeat_age(now_utc)
        heartbeat_stale = heartbeat_age > self._heartbeat_timeout_sec

        if self.episode_active:
            assert self._episode is not None  # for type checkers
            if heartbeat_success and all_core_fresh and climate_readable:
                await self._exit_episode(now_utc)
            else:
                self._state = STATE_SAFE_FALLBACK
            return self._state

        if faults:
            detail = "核心传感器不可用超过阈值: " + ", ".join(faults)
            if not allow_writes:
                self._set_state(
                    STATE_SENSOR_FAULT,
                    f"{detail}；主程序未处于 ACTIVE_CONTROL，观察模式跳过安全兜底写入",
                )
                _LOGGER.info("观察模式：核心传感器故障，跳过安全兜底写入")
                return self._state
            await self._enter_episode(
                now_utc,
                reason_code=FALLBACK_REASON_SENSOR,
                trigger="sensor",
                detail=detail,
                outdoor_cache=outdoor_cache,
                fallback_outdoor_c=fallback_outdoor_c,
                reported_target_c=reported_target_c,
            )
            return self._state

        if heartbeat_stale:
            detail = (
                f"超过 {self._heartbeat_timeout_sec} 秒未收到成功心跳"
                f"（当前 {heartbeat_age} 秒）"
            )
            if not allow_writes:
                self._set_state(
                    STATE_DISCONNECTED,
                    f"{detail}；主程序未处于 ACTIVE_CONTROL，观察模式跳过安全兜底写入",
                )
                _LOGGER.info("观察模式：心跳超时，跳过安全兜底写入")
                return self._state
            await self._enter_episode(
                now_utc,
                reason_code=FALLBACK_REASON_HEARTBEAT,
                trigger="heartbeat",
                detail=detail,
                outdoor_cache=outdoor_cache,
                fallback_outdoor_c=fallback_outdoor_c,
                reported_target_c=reported_target_c,
            )
            return self._state

        if self._config_error:
            self._set_state(STATE_CONFIG_ERROR, "桥接 Token 被拒绝，等待配置修正")
        elif invalid_now:
            self._set_state(
                STATE_SENSOR_FAULT,
                "核心传感器当前不可用或无法解析: " + ", ".join(invalid_now),
            )
        elif not heartbeat_success:
            error = self._last_error_kind.value if self._last_error_kind else "unknown"
            self._set_state(STATE_DISCONNECTED, f"最近一次心跳失败（{error}）")
        else:
            self._set_state(STATE_CONNECTED, "心跳与核心数据正常")
        return self._state

    async def _enter_episode(
        self,
        now: datetime,
        *,
        reason_code: str,
        trigger: str,
        detail: str,
        outdoor_cache: OutdoorCache | None,
        fallback_outdoor_c: float | None,
        reported_target_c: float | None,
    ) -> None:
        outdoor_selection = select_effective_outdoor(
            now=now,
            cache=outdoor_cache,
            fallback_outdoor_c=fallback_outdoor_c,
            default_outdoor_c=self._default_outdoor_c,
            max_age_sec=self._weather_cache_max_age_sec,
        )
        curve_target_raw = self._curve.clamped_target(
            outdoor_selection.t_out_c, self._min_target_c, self._max_target_c
        )
        curve_target = self._curve.target(
            outdoor_selection.t_out_c, self._min_target_c, self._max_target_c
        )
        target_selection = select_safe_fallback_command(
            reported_target_c,
            curve_target_raw,
            self._min_target_c,
            self._max_target_c,
        )
        command_target = target_selection.target_c
        command_error = target_selection.error
        baseline = target_selection.baseline_target_c
        if command_target is None:
            if command_error == FALLBACK_ERROR_BASELINE_UNAVAILABLE:
                detail = (
                    f"{detail}；触发时无可用云端目标水温基线"
                    f"（{FALLBACK_ERROR_BASELINE_UNAVAILABLE}），未下发安全命令"
                )
            elif command_error == FALLBACK_ERROR_STEP_BOUNDS_UNREACHABLE:
                detail = (
                    f"{detail}；本地硬限幅与基线±1°C区间无共同整数"
                    f"（{FALLBACK_ERROR_STEP_BOUNDS_UNREACHABLE}），未下发安全命令"
                )
            elif command_error == FALLBACK_ERROR_STEP_INVARIANT:
                detail = (
                    f"{detail}；安全命令最终校验失败"
                    f"（{FALLBACK_ERROR_STEP_INVARIANT}），未下发安全命令"
                )
            else:
                detail = f"{detail}；安全命令未通过本地约束，未下发"
        episode = SafeEpisode(
            active=True,
            reason_code=reason_code,
            detail=detail,
            started_at=now,
            trigger=trigger,
            effective_outdoor_c=outdoor_selection.t_out_c,
            outdoor_source=outdoor_selection.source,
            safe_target_c=command_target,
            baseline_target_c=baseline,
            curve_target_c=curve_target,
            command_error=command_error,
            notification_id=self._notifier.notification_id or self._notification_id,
        )
        self._episode = episode
        self._state = STATE_SAFE_FALLBACK
        if command_target is None:
            _LOGGER.warning(
                "进入 SAFE_FALLBACK：%s；曲线目标 %s°C，但未下发安全命令（%s）",
                detail,
                curve_target,
                command_error,
            )
        else:
            _LOGGER.warning(
                "进入 SAFE_FALLBACK：%s；室外 %.1f°C（%s）；曲线目标 %s°C；"
                "基线 %s°C；单步限幅后下发 %s°C",
                detail,
                outdoor_selection.t_out_c,
                outdoor_selection.source,
                curve_target,
                baseline,
                command_target,
            )

        # 先持久化 active 意图，再调用服务。这样 HA 在服务调用后、第二次持久化
        # 前重启时，也不会在同一 episode 内重复下发安全目标。
        await self._persist(now)

        if command_target is not None:
            try:
                await self._service_caller(command_target)
            except Exception as err:  # noqa: BLE001 - 保持告警，不循环重试
                episode.command_error = f"{type(err).__name__}"
                _LOGGER.error(
                    "安全目标 %s°C 下发失败，保持 SAFE_FALLBACK 告警：%s",
                    command_target,
                    type(err).__name__,
                )
            else:
                episode.command_applied = True
            episode.last_attempt_at = now

        try:
            await self._notifier.async_create_notification(episode)
        except Exception as err:  # noqa: BLE001 - 通知失败不改变安全状态
            _LOGGER.warning("创建安全兜底通知失败：%s", type(err).__name__)

        if self._notifier.has_notify_service and not episode.notify_attempted:
            episode.notify_attempted = True
            try:
                notify_error = await self._notifier.async_send_notify(episode)
            except Exception as err:  # noqa: BLE001 - 可选通知失败不重试
                notify_error = type(err).__name__
            if notify_error:
                _LOGGER.warning("可选 notify 服务调用失败：%s", notify_error)

        await self._persist(now)

    async def _exit_episode(self, now: datetime) -> None:
        assert self._episode is not None
        episode = self._episode
        was_applied = episode.command_applied
        episode.active = False
        episode.ended_at = now
        self._state = STATE_CONNECTED
        _LOGGER.info(
            "退出 SAFE_FALLBACK：心跳成功、核心传感器新鲜、climate 可读；"
            "安全目标曾%s执行",
            "成功" if was_applied else "未成功",
        )
        await self._persist(now)
        try:
            await self._notifier.async_dismiss_notification(episode)
        except Exception as err:  # noqa: BLE001 - 清理失败只记录
            _LOGGER.warning("清理安全兜底通知失败：%s", type(err).__name__)
        if self._notifier.has_notify_service:
            try:
                exit_notify_error = await self._notifier.async_send_exit_notify(episode)
            except Exception as err:  # noqa: BLE001 - 退出通知失败不重试
                exit_notify_error = type(err).__name__
            if exit_notify_error:
                _LOGGER.warning("退出安全兜底 notify 调用失败：%s", exit_notify_error)
        # 明确不恢复断联前目标，也不发起任何 climate 调用。
