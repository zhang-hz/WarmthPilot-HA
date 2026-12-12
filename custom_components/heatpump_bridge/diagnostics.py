"""HA diagnostics 下载支持（脱敏）。

职责：
- 提供 config entry 的诊断快照：运行时状态、episode、最后命令、有效配置。
- 强制 REDACT Bridge Token；不包含响应体、Cookie 或 HA 凭证。

边界：
- 不发起网络请求、不改变状态。
- 不把 Token 写入任何字段（包括嵌套 config/options）。
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_BRIDGE_TOKEN

TO_REDACT = {CONF_BRIDGE_TOKEN}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for one bridge entry."""
    runtime = getattr(entry, "runtime_data", None)
    payload: dict[str, Any] = {
        "entry": {
            "title": entry.title,
            "version": entry.version,
            "data": dict(entry.data),
            "options": dict(entry.options),
        }
    }
    if runtime is not None:
        coordinator = runtime.coordinator
        data = coordinator.data
        payload["runtime"] = {
            "state": data.state if data is not None else None,
            "last_poll_ok": data.last_poll_ok if data is not None else None,
            "last_success_at": (
                data.last_success_at.isoformat()
                if data is not None and data.last_success_at is not None
                else None
            ),
            "last_error_kind": (
                data.last_error_kind.value
                if data is not None and data.last_error_kind is not None
                else None
            ),
            "last_error": data.last_error_text if data is not None else None,
            "server_fsm": data.server_fsm if data is not None else None,
            "server_run_mode": data.server_run_mode if data is not None else None,
            "episode": (
                data.episode.to_dict()
                if data is not None and data.episode is not None
                else None
            ),
            "last_command": (
                {
                    "command_id": data.last_command.command_id,
                    "target_c": data.last_command.target_c,
                    "outcome": data.last_command.outcome,
                    "error": data.last_command.error,
                    "at": data.last_command.at.isoformat(),
                }
                if data is not None and data.last_command is not None
                else None
            ),
            "last_applied_command_id": (
                data.last_applied_command_id if data is not None else None
            ),
            "server_instance_id": (
                data.server_instance_id if data is not None else None
            ),
            "persist_error": runtime.watchdog.persist_error,
            "request_timeout_sec": coordinator.request_timeout_sec,
            "poll_interval_sec": coordinator.config.get("poll_interval_sec"),
        }
    return async_redact_data(payload, TO_REDACT)
