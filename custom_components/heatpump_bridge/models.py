"""跨模块共享的小型数据结构。

职责：
- 定义快照健康度、室外缓存、安全 episode 与最后命令记录，供纯逻辑和 HA 层使用。
- 负责 episode/命令记录的 JSON 序列化与容错反序列化，保证 Store 重启恢复。

边界：
- 不执行 I/O、不调用服务、不读时钟。
- 不依赖 Home Assistant。

关键不变量：
- episode 的触发原因、室外来源、安全目标和通知 ID 可持久化并可恢复。
- 反序列化不会把缺失字段伪造成“已执行”；无法确认执行的 episode 保持 active
  且 command_applied=False，避免重启后重复下发。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .timeutil import TimeFormatError, format_rfc3339, parse_rfc3339


@dataclass(frozen=True)
class OutdoorCache:
    """服务端响应中的室外温度缓存。

    ``fetched_at`` 是服务端天气抓取时间，用于桥接 ``weather_cache_max_age_sec``
    新鲜度判断；``t_out_c`` 为 None 表示服务端当前没有可用室外值。
    """

    t_out_c: float | None
    fetched_at: datetime | None
    stale: bool = False


@dataclass(frozen=True)
class CoreSensorHealth:
    """一个核心传感器对本地看门狗的可见健康度。

    ``available`` 表示当前 state 可解析为有限数值；``age_sec`` 是相对实体
    ``last_reported`` 的原始年龄（未做 sensor_timeout+1 填充），用于区分单次抖动
    与持续不可用。``changed_at`` 是 ``last_updated``（状态最后一次变化），可作为
    unavailable 状态的起始时间。
    """

    available: bool
    age_sec: int | None
    changed_at: datetime | None


@dataclass(frozen=True)
class CommandExecutionResult:
    """一次命令处理的可审计结果。

    outcome:
        ``none`` 没有命令；``applied`` 成功执行并已 ACK；``duplicate`` 已执行过；
        ``expired`` 过期/过旧；``rejected`` 类型、整数或限幅校验失败；
        ``failed`` climate 服务调用失败；``suppressed`` 本地安全门（安全兜底、服务端冻结 FSM 或单步约束）拒绝执行。
    """

    outcome: str
    command_id: int | None = None
    target_c: int | None = None
    error: str | None = None
    applied: bool = False


@dataclass
class SafeEpisode:
    """本地安全兜底 episode。

    一个 episode 内只允许一次安全目标下发；所有字段都会写入 HA Store，重启后
    由看门狗恢复。``command_applied`` 只表示服务调用成功，不表示云端已回读。
    """

    active: bool
    reason_code: str
    detail: str
    started_at: datetime
    trigger: str
    effective_outdoor_c: float | None = None
    outdoor_source: str | None = None
    safe_target_c: int | None = None
    baseline_target_c: float | None = None
    curve_target_c: int | None = None
    command_applied: bool = False
    command_error: str | None = None
    last_attempt_at: datetime | None = None
    notification_id: str | None = None
    notify_attempted: bool = False
    ended_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize to Store-safe primitives (UTC RFC3339 strings)."""
        return {
            "active": self.active,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "started_at": format_rfc3339(self.started_at),
            "ended_at": format_rfc3339(self.ended_at) if self.ended_at else None,
            "trigger": self.trigger,
            "effective_outdoor_c": self.effective_outdoor_c,
            "outdoor_source": self.outdoor_source,
            "safe_target_c": self.safe_target_c,
            "baseline_target_c": self.baseline_target_c,
            "curve_target_c": self.curve_target_c,
            "command_applied": self.command_applied,
            "command_error": self.command_error,
            "last_attempt_at": (
                format_rfc3339(self.last_attempt_at) if self.last_attempt_at else None
            ),
            "notification_id": self.notification_id,
            "notify_attempted": self.notify_attempted,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> SafeEpisode | None:
        """Parse a persisted episode, returning None for absent/invalid data.

        对于 active episode，即使部分可选字段缺失也保留 active 状态；只有完全
        无法判断是否 active 的数据才被丢弃。调用方应把无法确认的历史视为异常并
        记录日志，而不会因此重复执行安全命令。
        """
        if not isinstance(raw, dict):
            return None
        try:
            started_at = parse_rfc3339(raw.get("started_at"))
        except TimeFormatError:
            return None
        active = bool(raw.get("active", False))
        reason_code = raw.get("reason_code")
        trigger = raw.get("trigger")
        if not isinstance(reason_code, str) or not reason_code:
            reason_code = "restored_episode"
        if not isinstance(trigger, str) or not trigger:
            trigger = reason_code
        detail = raw.get("detail") if isinstance(raw.get("detail"), str) else ""
        outdoor = raw.get("effective_outdoor_c")
        if isinstance(outdoor, bool) or not isinstance(outdoor, (int, float)):
            outdoor = None
        source = raw.get("outdoor_source")
        if not isinstance(source, str):
            source = None
        target = raw.get("safe_target_c")
        if isinstance(target, bool) or not isinstance(target, int):
            target = None
        baseline = raw.get("baseline_target_c")
        if (
            isinstance(baseline, bool)
            or not isinstance(baseline, (int, float))
            or not math.isfinite(float(baseline))
        ):
            baseline = None
        curve_target = raw.get("curve_target_c")
        if isinstance(curve_target, bool) or not isinstance(curve_target, int):
            curve_target = None
        command_error = raw.get("command_error")
        if not isinstance(command_error, str):
            command_error = None
        notification_id = raw.get("notification_id")
        if not isinstance(notification_id, str):
            notification_id = None
        ended_at: datetime | None = None
        if raw.get("ended_at") is not None:
            try:
                ended_at = parse_rfc3339(raw.get("ended_at"))
            except TimeFormatError:
                ended_at = None
        last_attempt_at: datetime | None = None
        if raw.get("last_attempt_at") is not None:
            try:
                last_attempt_at = parse_rfc3339(raw.get("last_attempt_at"))
            except TimeFormatError:
                last_attempt_at = None
        return cls(
            active=active,
            reason_code=reason_code,
            detail=detail,
            started_at=started_at,
            trigger=trigger,
            effective_outdoor_c=float(outdoor) if outdoor is not None else None,
            outdoor_source=source,
            safe_target_c=target,
            baseline_target_c=float(baseline) if baseline is not None else None,
            curve_target_c=curve_target,
            command_applied=bool(raw.get("command_applied", False)),
            command_error=command_error,
            last_attempt_at=last_attempt_at,
            notification_id=notification_id,
            notify_attempted=bool(raw.get("notify_attempted", False)),
            ended_at=ended_at,
        )


@dataclass(frozen=True)
class CommandRecord:
    """Diagnostic snapshot of the most recent command interaction."""

    command_id: int | None
    target_c: int | None
    outcome: str
    at: datetime
    error: str | None = None

    @property
    def label(self) -> str:
        """User-facing single-line label for the diagnostic sensor."""
        if self.command_id is None:
            return "无"
        target = f"{self.target_c}°C" if self.target_c is not None else "未知目标"
        outcome = {
            "applied": "已执行",
            "failed": "执行失败",
            "expired": "已过期丢弃",
            "rejected": "协议校验拒绝",
            "duplicate": "重复命令已忽略",
            "suppressed": "本地安全门抑制",
        }.get(self.outcome, self.outcome)
        return f"#{self.command_id} → {target}（{outcome}）"
