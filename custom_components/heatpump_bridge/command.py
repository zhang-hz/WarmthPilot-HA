"""目标水温命令校验与执行。

职责：
- 每个轮询最多执行一条服务端命令；校验类型、JSON 整数、过期时间/最大年龄、
  本地硬限幅、服务端 hold FSM、采数模式和相对回报目标的 1°C 单步。
- 只通过注入的 ``service_caller`` 调用一次 ``climate.set_temperature``。
- 成功后更新 ``last_applied_command_id``；失败不 ACK、不重试同一 ID。

边界：
- 不发起 HTTP、不解析响应、不触发安全兜底；服务调用失败不是看门狗触发条件。
- 不调用模式/开关机/风扇/化霜/水泵等任何其他服务（调用方只提供一个白名单
  入口，本模块没有其他服务名）。
- 不自行钳位越界目标：拒绝并记录协议错误，避免与服务端目标不一致。

关键不变量：
- 执行成功前绝不更新 ACK ID。
- 同一命令 ID 只执行一次；失败 ID 在进程内不再重试。
- 目标必须是整数 °C，不能用 31.0 或 31.5 猜测执行。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any

from .const import (
    COMMAND_TYPE_CONTROL,
    CONF_MAX_COMMAND_AGE_SEC,
    CONF_MAX_TARGET_C,
    CONF_MIN_TARGET_C,
    FSM_ACTIVE_CONTROL,
    HOLD_FSM_STATES,
    KNOWN_COMMAND_TYPES,
    MAX_COMMAND_STEP_C,
    RUN_MODE_ACTIVE_CONTROL,
)
from .models import CommandExecutionResult
from .protocol import CommandData
from .timeutil import age_seconds

_LOGGER = logging.getLogger(__name__)

ServiceCaller = Callable[[int], Awaitable[None]]

_UNSET: Any = object()


class CommandExecutor:
    """Validate and execute at most one temperature command per response.

    Accepted documented types are ``control``, ``echo_probe`` and ``echo_restore``.
    All three are normal temperature writes through the same
    ``climate.set_temperature`` callback; none has a separate control path.

    Args:
        config: 归一化配置，读取本地硬限幅与 ``max_command_age_sec``。
        last_applied_command_id: Store 恢复的最近成功命令 ID。
        service_caller: 唯一允许的服务调用入口；实现必须是
            ``climate.set_temperature`` 且 entity_id 固定为配置实体。
    """

    def __init__(
        self,
        config: Mapping[str, Any],
        *,
        last_applied_command_id: int | None,
        service_caller: ServiceCaller,
    ) -> None:
        self._min_target_c = int(config[CONF_MIN_TARGET_C])
        self._max_target_c = int(config[CONF_MAX_TARGET_C])
        self._max_command_age_sec = int(config[CONF_MAX_COMMAND_AGE_SEC])
        self._last_applied_command_id = last_applied_command_id
        self._service_caller = service_caller
        self._failed_command_ids: set[int] = set()

    @property
    def last_applied_command_id(self) -> int | None:
        """Most recent command ID whose service call succeeded (ACK candidate)."""
        return self._last_applied_command_id

    def reset_ack(self) -> None:
        """Forget the previous server epoch's ACK and failed command IDs."""
        self._last_applied_command_id = None
        self._failed_command_ids.clear()

    def validate(
        self,
        command: CommandData,
        now: datetime,
        *,
        reported_target_c: float | None | Any = _UNSET,
        fsm_state: str | None | Any = _UNSET,
        run_mode: str | None | Any = _UNSET,
    ) -> tuple[str, str] | None:
        """Return ``(outcome, error)`` for a command that must not execute.

        ``None`` means the command passed all local gates and may be executed.
        This method is side-effect free, which keeps command tests deterministic.

        The optional snapshot/control context adds defense-in-depth gates:
        server hold/manual-pause states, data-collection mode for normal
        control commands, and the 1°C step relative to the target reported by the
        climate entity in this snapshot. A caller that omits them keeps the
        original wire-validation behavior; the coordinator always supplies them.
        """
        if self._last_applied_command_id is not None and (
            command.id <= self._last_applied_command_id
        ):
            return ("duplicate", f"命令 {command.id} 已应用")
        if command.id in self._failed_command_ids:
            return ("failed", f"命令 {command.id} 此前执行失败，等待服务端重新生成")
        if command.type not in KNOWN_COMMAND_TYPES:
            return ("rejected", f"未知命令类型 {command.type}")
        if isinstance(command.target_temp_c, bool) or not isinstance(
            command.target_temp_c, int
        ):
            return ("rejected", "命令目标不是整数")
        if not self._min_target_c <= command.target_temp_c <= self._max_target_c:
            return (
                "rejected",
                (
                    f"命令目标 {command.target_temp_c}°C 超出本地硬限幅 "
                    f"[{self._min_target_c}, {self._max_target_c}]"
                ),
            )
        # 先检查服务端过期时间，再检查桥接本地最大年龄；两者任一不满足都丢弃。
        if now >= command.expires_at:
            return ("expired", f"命令 {command.id} 已过 expires_at")
        issued_age = age_seconds(now, command.issued_at)
        if issued_age is not None and issued_age > self._max_command_age_sec:
            return ("expired", f"命令 {command.id} 超过 max_command_age_sec")

        if fsm_state is not _UNSET and fsm_state in HOLD_FSM_STATES:
            return (
                "suppressed",
                f"服务端 FSM {fsm_state} 冻结新写入，抑制命令 {command.id}",
            )
        if (
            command.type == COMMAND_TYPE_CONTROL
            and fsm_state is not _UNSET
            and run_mode is not _UNSET
            and (run_mode != RUN_MODE_ACTIVE_CONTROL or fsm_state != FSM_ACTIVE_CONTROL)
        ):
            return (
                "suppressed",
                f"服务端非 ACTIVE_CONTROL（{run_mode}/{fsm_state}），抑制控制命令 {command.id}",
            )
        if reported_target_c is not _UNSET:
            baseline = (
                float(reported_target_c)
                if isinstance(reported_target_c, (int, float))
                and not isinstance(reported_target_c, bool)
                else None
            )
            if baseline is None or not math.isfinite(baseline):
                return (
                    "suppressed",
                    f"命令 {command.id} 无可用回报目标基线，抑制写入",
                )
            if abs(command.target_temp_c - baseline) > MAX_COMMAND_STEP_C + 1e-6:
                return (
                    "suppressed",
                    (
                        f"命令 {command.id} 目标 {command.target_temp_c}°C 相对回报目标 "
                        f"{baseline:g}°C 超过 {MAX_COMMAND_STEP_C:g}°C"
                    ),
                )
        return None

    async def async_execute(
        self,
        command: CommandData | None,
        now: datetime,
        *,
        reported_target_c: float | None | Any = _UNSET,
        fsm_state: str | None | Any = _UNSET,
        run_mode: str | None | Any = _UNSET,
    ) -> CommandExecutionResult:
        """Validate and maybe execute one command.

        失败/过期/重复均返回可审计结果，不向上抛异常；协调器据此更新诊断实体
        和持久化状态。服务调用成功前不会更新 ``last_applied_command_id``。
        """
        if command is None:
            return CommandExecutionResult(outcome="none")
        rejected = self.validate(
            command,
            now,
            reported_target_c=reported_target_c,
            fsm_state=fsm_state,
            run_mode=run_mode,
        )
        if rejected is not None:
            outcome, error = rejected
            if outcome in {"rejected", "expired"}:
                _LOGGER.warning("命令 %s 未执行：%s", command.id, error)
            else:
                _LOGGER.debug("命令 %s 跳过：%s", command.id, error)
            if outcome == "expired":
                # 过期命令可能在服务端仍处于 pending；不加入失败集合，后续同 ID
                # 也不会再执行（expires_at 不会变新），但允许服务端重新生成新 ID。
                pass
            return CommandExecutionResult(
                outcome=outcome,
                command_id=command.id,
                target_c=command.target_temp_c,
                error=error,
            )

        try:
            await self._service_caller(command.target_temp_c)
        except Exception as err:  # noqa: BLE001 - 服务失败必须记录而不触发看门狗
            self._failed_command_ids.add(command.id)
            error = f"climate.set_temperature 调用失败: {type(err).__name__}"
            _LOGGER.error(
                "命令 %s（类型 %s）执行失败：%s",
                command.id,
                command.type,
                error,
            )
            return CommandExecutionResult(
                outcome="failed",
                command_id=command.id,
                target_c=command.target_temp_c,
                error=error,
            )

        self._last_applied_command_id = command.id
        _LOGGER.info(
            "命令 %s（类型 %s）已执行：target=%s°C",
            command.id,
            command.type,
            command.target_temp_c,
        )
        return CommandExecutionResult(
            outcome="applied",
            command_id=command.id,
            target_c=command.target_temp_c,
            applied=True,
        )

    def suppress_for_mode(
        self, command: CommandData | None, run_mode: str
    ) -> CommandExecutionResult:
        """Record a command discarded because the main program is not active.

        Observation mode applies to every command type, including echo probes.
        No ACK candidate is produced; the server command expires unacknowledged.
        """
        if command is None:
            return CommandExecutionResult(outcome="none")
        _LOGGER.info(
            "主程序模式 %s 为观察模式，抑制命令 %s（不写入、不 ACK）",
            run_mode,
            command.id,
        )
        return CommandExecutionResult(
            outcome="suppressed",
            command_id=command.id,
            target_c=command.target_temp_c,
            error=f"主程序模式 {run_mode} 不允许写入",
        )

    def suppress(self, command: CommandData | None) -> CommandExecutionResult:
        """Record a command discarded because a safe fallback episode is active."""
        if command is None:
            return CommandExecutionResult(outcome="none")
        _LOGGER.warning("安全兜底期间抑制服务端命令 %s", command.id)
        return CommandExecutionResult(
            outcome="suppressed",
            command_id=command.id,
            target_c=command.target_temp_c,
            error="安全兜底 episode 活动中，不执行正常命令",
        )
