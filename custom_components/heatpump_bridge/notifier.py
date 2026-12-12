"""安全兜底的持久通知与可选 notify 服务适配器。

职责：
- 进入 episode 时创建/更新 ``persistent_notification``，恢复时重建，退出时清理。
- 可选调用配置的 ``notify.*`` 服务一次；失败只记录错误，不重试。
- 所有文案为简体中文，且不包含 Bridge Token、URL 或云端凭证。

边界：
- 不判断是否进入/退出 episode；由 SafeWatchdog 调用。
- 不写 Store；通知 ID 由看门狗持久化。
- 不阻塞事件循环：persistent_notification 是同步内存操作，notify 服务调用是异步。
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant

from .const import (
    FALLBACK_ERROR_BASELINE_UNAVAILABLE,
    FALLBACK_ERROR_STEP_BOUNDS_UNREACHABLE,
    FALLBACK_ERROR_STEP_INVARIANT,
    OUTDOOR_SOURCE_DEFAULT,
    OUTDOOR_SOURCE_FALLBACK_ENTITY,
    OUTDOOR_SOURCE_SERVER_CACHE,
    PERSISTENT_NOTIFICATION_PREFIX,
)
from .models import SafeEpisode
from .timeutil import format_rfc3339

_LOGGER = logging.getLogger(__name__)

_TITLE = "WarmthPilot 安全兜底"
_TITLE_RESTORED = "WarmthPilot 安全兜底（已恢复状态）"
_TITLE_EXIT = "WarmthPilot 安全兜底已退出"

_SOURCE_LABELS = {
    OUTDOOR_SOURCE_SERVER_CACHE: "服务端天气缓存",
    OUTDOOR_SOURCE_FALLBACK_ENTITY: "HA 备用室外实体",
    OUTDOOR_SOURCE_DEFAULT: "配置默认室外温度",
}


def _notification_id(entry_id: str) -> str:
    return f"{PERSISTENT_NOTIFICATION_PREFIX}_{entry_id}"


class BridgeNotifier:
    """Build and send safe fallback notifications for one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        notify_service: str | None,
    ) -> None:
        self._hass = hass
        self.notification_id = _notification_id(entry_id)
        self._notify_service = notify_service

    @property
    def has_notify_service(self) -> bool:
        """Whether a valid ``notify.<service>`` was configured."""
        return self._notify_service is not None

    def _message(self, episode: SafeEpisode, *, restored: bool = False) -> str:
        outdoor = (
            f"{episode.effective_outdoor_c:.1f}°C"
            if episode.effective_outdoor_c is not None
            else "未知"
        )
        source = _SOURCE_LABELS.get(
            episode.outdoor_source or "", episode.outdoor_source or "未知"
        )
        target = (
            f"{episode.safe_target_c}°C"
            if episode.safe_target_c is not None
            else "未下发"
        )
        lines = [
            "本地安全看门狗已启用固定目标水温。",
            "",
            f"原因：{episode.detail or episode.reason_code}",
            f"室外温度：{outdoor}（来源：{source}）",
            f"安全目标：{target}",
            f"开始时间：{format_rfc3339(episode.started_at)}",
        ]
        if episode.baseline_target_c is not None and episode.curve_target_c is not None:
            lines.append(
                "单步限制：触发时云端目标 "
                f"{episode.baseline_target_c:.1f}°C，曲线目标 "
                f"{episode.curve_target_c}°C；先按单次最多 1°C 移动，"
                "再应用本地硬限幅后下发。"
            )
        if restored:
            lines.extend(
                [
                    "",
                    "Home Assistant 重启后已恢复该安全 episode；同一 episode 内不会重复下发水温。",
                ]
            )
        elif episode.command_error == FALLBACK_ERROR_BASELINE_UNAVAILABLE:
            lines.extend(
                [
                    "",
                    (
                        "未下发安全命令：触发时没有可用且可信的云端目标水温基线"
                        f"（{FALLBACK_ERROR_BASELINE_UNAVAILABLE}）。"
                    ),
                    "看门狗保持 SAFE_FALLBACK 告警，不猜测目标；本 episode 内不重试。",
                ]
            )
        elif episode.command_error == FALLBACK_ERROR_STEP_BOUNDS_UNREACHABLE:
            lines.extend(
                [
                    "",
                    (
                        "未下发安全命令：本地硬限幅区间与基线±1°C区间没有共同整数"
                        f"（{FALLBACK_ERROR_STEP_BOUNDS_UNREACHABLE}）。"
                    ),
                    "本地硬限幅和单次最多 1°C 均不可违反；看门狗保持告警且本 episode 内不重试。",
                ]
            )
        elif episode.command_error == FALLBACK_ERROR_STEP_INVARIANT:
            lines.extend(
                [
                    "",
                    (
                        "未下发安全命令：安全目标最终校验失败"
                        f"（{FALLBACK_ERROR_STEP_INVARIANT}）。"
                    ),
                    "看门狗保持 SAFE_FALLBACK 告警且本 episode 内不重试。",
                ]
            )
        elif episode.command_applied:
            lines.extend(["", "安全目标已通过 climate.set_temperature 下发一次。"])
        elif episode.command_error:
            lines.extend(
                [
                    "",
                    f"注意：安全目标下发失败（{episode.command_error}）。",
                    "看门狗保持告警且不会高频重试；恢复在线后由服务端重新建立目标。",
                ]
            )
        else:
            lines.extend(["", "安全目标尚未确认执行。"])
        lines.extend(
            [
                "",
                (
                    "服务端心跳恢复、三个核心传感器新鲜且 climate 模式/目标可读后，"
                    "桥接会自动退出兜底；不会恢复断联前的旧目标。"
                ),
            ]
        )
        return "\n".join(lines)

    def _create(self, episode: SafeEpisode, *, restored: bool = False) -> None:
        # ID 来自持久化 episode；没有时用本 entry 的稳定 ID，保证重启后可清理。
        notification_id = episode.notification_id or self.notification_id
        episode.notification_id = notification_id
        persistent_notification.async_create(
            self._hass,
            self._message(episode, restored=restored),
            title=_TITLE_RESTORED if restored else _TITLE,
            notification_id=notification_id,
        )

    async def async_create_notification(self, episode: SafeEpisode) -> None:
        """Create/update the active episode persistent notification."""
        self._create(episode)

    async def async_restore_notification(self, episode: SafeEpisode) -> None:
        """Recreate persistent notification after HA restart; no mobile notify."""
        self._create(episode, restored=True)

    async def async_dismiss_notification(self, episode: SafeEpisode) -> None:
        """Dismiss the persistent notification for an ended episode."""
        notification_id = episode.notification_id or self.notification_id
        persistent_notification.async_dismiss(self._hass, notification_id)

    def _exit_message(self, episode: SafeEpisode) -> str:
        target = (
            f"{episode.safe_target_c}°C"
            if episode.safe_target_c is not None
            else "未下发"
        )
        lines = [
            "安全看门狗已退出 SAFE_FALLBACK。",
            "",
            "恢复条件已满足：成功心跳、三个核心传感器新鲜、climate 模式/目标可读。",
            f"本 episode 安全目标：{target}",
            f"结束时间：{format_rfc3339(episode.ended_at or episode.started_at)}",
        ]
        if episode.command_error == FALLBACK_ERROR_BASELINE_UNAVAILABLE:
            lines.append("本 episode 未下发安全命令（触发时无可信云端目标水温基线）。")
        elif episode.command_error:
            lines.append(f"本 episode 安全命令曾失败（{episode.command_error}）。")
        lines.extend(
            [
                "",
                "未恢复断联前的旧目标；后续目标由服务端重新下发。",
            ]
        )
        return "\n".join(lines)

    async def _call_notify(self, title: str, message: str) -> str | None:
        if not self._notify_service:
            return None
        domain, service = self._notify_service.split(".", 1)
        data: dict[str, Any] = {"title": title, "message": message}
        try:
            await self._hass.services.async_call(domain, service, data, blocking=True)
        except Exception as err:  # noqa: BLE001 - 可选通知失败不重试
            _LOGGER.warning(
                "调用 %s 失败：%s", self._notify_service, type(err).__name__
            )
            return type(err).__name__
        return None

    async def async_send_notify(self, episode: SafeEpisode) -> str | None:
        """Call the configured notify service once on episode entry.

        Returns:
            None on success or when no service is configured; otherwise an error
            type name suitable for logs/Store (never a token or full payload).
        """
        return await self._call_notify(_TITLE, self._message(episode))

    async def async_send_exit_notify(self, episode: SafeEpisode) -> str | None:
        """Call the configured notify service once on episode exit.

        Failure is tolerated and never retried; message contains no token or URL.
        """
        return await self._call_notify(_TITLE_EXIT, self._exit_message(episode))
