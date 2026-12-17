"""HA harness 集成测试：实体创建、命令服务白名单、通知、卸载。"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from conftest import utc
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.heatpump_bridge.const import (
    CONF_FORCE_OBSERVE,
    DOMAIN,
    SAFETY_KEYS,
)
from custom_components.heatpump_bridge.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.heatpump_bridge.errors import (
    BridgeAuthError,
    BridgeConnectionError,
)
from custom_components.heatpump_bridge.models import SafeEpisode
from custom_components.heatpump_bridge.notifier import BridgeNotifier
from custom_components.heatpump_bridge.protocol import BridgeResponse, CommandData
from custom_components.heatpump_bridge.store import BridgeStore


def _default_response(
    command=None,
    outdoor=None,
    *,
    run_mode: str = "ACTIVE_CONTROL",
    fsm_state: str = "ACTIVE_CONTROL",
    server_instance_id: str | None = "test-server",
) -> BridgeResponse:
    return BridgeResponse(
        server_time=utc(2026, 1, 2, 12),
        bridge_state="CONNECTED",
        heartbeat_timeout_sec=300,
        run_mode=run_mode,
        fsm_state=fsm_state,
        fsm_reason="测试响应",
        outdoor=outdoor,
        command=command,
        server_instance_id=server_instance_id,
    )


def _command(
    command_id: int,
    target: int,
    now=None,
    *,
    command_type: str = "control",
) -> CommandData:
    now = now or dt_util.utcnow()
    return CommandData(
        id=command_id,
        type=command_type,
        target_temp_c=target,
        issued_at=now,
        expires_at=now + timedelta(seconds=120),
        reason_code="active_adjust",
    )


class FakeSession:
    async def close(self) -> None:
        pass


class FakeBridgeClient:
    instances: list[FakeBridgeClient] = []  # noqa: RUF012 - test fixture registry
    initial_error: Exception | None = None

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.posted: list[dict] = []
        self.responses: list[BridgeResponse] = []
        self.errors: list[Exception] = (
            [FakeBridgeClient.initial_error] if FakeBridgeClient.initial_error else []
        )
        self.closed = False
        FakeBridgeClient.instances.append(self)

    async def async_post_snapshot(self, payload: dict) -> BridgeResponse:
        self.posted.append(payload)
        if self.errors:
            raise self.errors.pop(0)
        if self.responses:
            return self.responses.pop(0)
        return _default_response()

    async def async_ping(self):
        return AsyncMock()

    async def async_close(self) -> None:
        self.closed = True


async def _set_states(hass) -> None:
    now = dt_util.utcnow()
    hass.states.async_set(
        "climate.living_heatpump",
        "heat",
        {"temperature": 32, "supported_features": 1},
        timestamp=now.timestamp(),
    )
    hass.states.async_set("sensor.supply", "35.2", timestamp=now.timestamp())
    hass.states.async_set("sensor.return", "31.4", timestamp=now.timestamp())
    hass.states.async_set("sensor.floor_supply", "33.2", timestamp=now.timestamp())
    hass.states.async_set("sensor.floor_return", "28.1", timestamp=now.timestamp())
    hass.states.async_set("sensor.indoor", "22.1", timestamp=now.timestamp())
    hass.states.async_set("sensor.indoor_bedroom", "21.5", timestamp=now.timestamp())
    hass.states.async_set("sensor.comp_actual_freq", "42", timestamp=now.timestamp())
    hass.states.async_set("sensor.comp_target_freq", "45", timestamp=now.timestamp())
    hass.states.async_set("sensor.outdoor_fallback", "4.5", timestamp=now.timestamp())


async def _setup_entry(
    hass,
    base_config: dict,
    entry_id: str = "bridge_entry",
    *,
    initial_error: Exception | None = None,
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="WarmthPilot 热泵桥接",
        data=base_config,
        options={},
        entry_id=entry_id,
    )
    entry.add_to_hass(hass)
    FakeBridgeClient.initial_error = initial_error
    try:
        with (
            patch("custom_components.heatpump_bridge.BridgeClient", FakeBridgeClient),
            patch(
                "custom_components.heatpump_bridge.async_create_clientsession",
                AsyncMock(return_value=FakeSession()),
            ),
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
    finally:
        FakeBridgeClient.initial_error = None
    return entry


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_entity_creation_command_execution_and_ack(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    calls: list[dict] = []
    forbidden: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    async def forbidden_service(call):
        forbidden.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    hass.services.async_register("climate", "set_hvac_mode", forbidden_service)
    hass.services.async_register("climate", "turn_off", forbidden_service)

    entry = await _setup_entry(hass, base_config)
    fake = FakeBridgeClient.instances[-1]
    runtime = entry.runtime_data
    assert runtime is not None

    registry_entries = [
        item
        for item in er.async_get(hass).entities.values()
        if item.config_entry_id == entry.entry_id
    ]
    assert len(registry_entries) == 8
    assert sum(1 for item in registry_entries if item.domain == "sensor") == 6
    assert sum(1 for item in registry_entries if item.domain == "binary_sensor") == 2
    for item in registry_entries:
        assert hass.states.get(item.entity_id) is not None
    assert hass.states.get("climate.living_heatpump").state == "heat"

    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, entry.entry_id)})
    assert device is not None

    # 下一次响应携带命令；只允许 climate.set_temperature。
    fake.responses.append(_default_response(command=_command(42, 31)))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert calls == [{"entity_id": "climate.living_heatpump", "temperature": 31}]
    assert forbidden == []
    assert runtime.executor.last_applied_command_id == 42

    # 后续快照回传已应用 ID；命令不重复执行。
    fake.responses.append(_default_response(command=_command(42, 31)))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert calls == [{"entity_id": "climate.living_heatpump", "temperature": 31}]
    assert fake.posted[-1]["last_applied_command_id"] == 42
    assert runtime.coordinator.data.state == "CONNECTED"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_climate_service_failure_does_not_trigger_fallback(
    hass, base_config: dict
) -> None:
    await _set_states(hass)

    async def failing(call):
        raise RuntimeError("device offline")

    hass.services.async_register("climate", "set_temperature", failing)
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_failure")
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]

    fake.responses.append(_default_response(command=_command(7, 31)))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert runtime.executor.last_applied_command_id is None
    assert runtime.watchdog.state == "CONNECTED"
    assert runtime.watchdog.episode is None
    assert runtime.coordinator.data.last_command.outcome == "failed"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_unload_stops_coordinator_and_closes_client(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_unload")
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]
    assert runtime is not None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert fake.closed is True
    assert getattr(entry, "runtime_data", None) is None
    assert runtime.coordinator._shutdown_requested is True


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_persistent_notification_and_optional_notify(
    hass, monkeypatch, base_config: dict
) -> None:
    created: list[dict] = []
    dismissed: list[str] = []
    notify_calls: list[dict] = []

    def fake_create(hass_, message, title=None, notification_id=None):
        created.append(
            {"message": message, "title": title, "notification_id": notification_id}
        )

    def fake_dismiss(hass_, notification_id):
        dismissed.append(notification_id)

    async def notify_handler(call):
        notify_calls.append(dict(call.data))

    monkeypatch.setattr(
        "custom_components.heatpump_bridge.notifier.persistent_notification.async_create",
        fake_create,
    )
    monkeypatch.setattr(
        "custom_components.heatpump_bridge.notifier.persistent_notification.async_dismiss",
        fake_dismiss,
    )
    hass.services.async_register("notify", "test_phone", notify_handler)

    notifier = BridgeNotifier(hass, "notif_entry", "notify.test_phone")
    episode = SafeEpisode(
        active=True,
        reason_code="heartbeat_timeout",
        detail="超过 300 秒未收到成功心跳",
        started_at=utc(2026, 1, 2, 12),
        trigger="heartbeat",
        effective_outdoor_c=0.0,
        outdoor_source="default",
        safe_target_c=33,
        baseline_target_c=32.0,
        curve_target_c=35,
        command_applied=True,
        ended_at=utc(2026, 1, 2, 12, 5),
    )
    await notifier.async_create_notification(episode)
    await notifier.async_send_notify(episode)
    await notifier.async_dismiss_notification(episode)
    await notifier.async_send_exit_notify(episode)

    assert len(created) == 1
    assert created[0]["notification_id"] == "heatpump_bridge_safe_fallback_notif_entry"
    assert "安全目标：33°C" in created[0]["message"]
    assert "触发时云端目标 32.0°C" in created[0]["message"]
    assert "超过 300 秒未收到成功心跳" in created[0]["message"]
    assert base_config["bridge_token"] not in created[0]["message"]
    assert len(notify_calls) == 2
    assert notify_calls[0]["title"] == "WarmthPilot 安全兜底"
    assert "安全目标：33°C" in notify_calls[0]["message"]
    assert notify_calls[1]["title"] == "WarmthPilot 安全兜底已退出"
    assert "已退出 SAFE_FALLBACK" in notify_calls[1]["message"]
    assert "未恢复断联前的旧目标" in notify_calls[1]["message"]
    assert base_config["bridge_token"] not in notify_calls[1]["message"]
    assert dismissed == ["heatpump_bridge_safe_fallback_notif_entry"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_notification_explains_missing_baseline(
    hass, monkeypatch, base_config: dict
) -> None:
    created: list[dict] = []

    def fake_create(hass_, message, title=None, notification_id=None):
        created.append(
            {"message": message, "title": title, "notification_id": notification_id}
        )

    monkeypatch.setattr(
        "custom_components.heatpump_bridge.notifier.persistent_notification.async_create",
        fake_create,
    )
    notifier = BridgeNotifier(hass, "notif_baseline", None)
    episode = SafeEpisode(
        active=True,
        reason_code="heartbeat_timeout",
        detail="超过 300 秒未收到成功心跳；触发时无可用云端目标水温基线",
        started_at=utc(2026, 1, 2, 12),
        trigger="heartbeat",
        effective_outdoor_c=-5.0,
        outdoor_source="fallback_entity",
        safe_target_c=None,
        curve_target_c=35,
        command_error="baseline_unavailable",
    )
    await notifier.async_create_notification(episode)
    assert len(created) == 1
    assert "baseline_unavailable" in created[0]["message"]
    assert "未下发安全命令" in created[0]["message"]
    assert "安全目标：未下发" in created[0]["message"]
    assert base_config["bridge_token"] not in created[0]["message"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_token_not_logged_during_setup(hass, base_config: dict, caplog) -> None:
    await _set_states(hass)
    caplog.set_level(logging.DEBUG)
    await _setup_entry(hass, base_config, entry_id="bridge_entry_logs")
    assert base_config["bridge_token"] not in caplog.text


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_offline_setup_keeps_diagnostics_and_disconnected_state(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    entry = await _setup_entry(
        hass,
        base_config,
        entry_id="bridge_entry_offline",
        initial_error=BridgeConnectionError(),
    )
    runtime = entry.runtime_data
    assert runtime is not None
    assert runtime.watchdog.state == "DISCONNECTED"
    assert runtime.watchdog.episode is None

    registry_entries = [
        item
        for item in er.async_get(hass).entities.values()
        if item.config_entry_id == entry.entry_id
    ]
    state_entity = next(
        item for item in registry_entries if item.unique_id.endswith("_state")
    )
    connected_entity = next(
        item
        for item in registry_entries
        if item.unique_id.endswith("_server_connected")
    )
    assert hass.states.get(state_entity.entity_id).state == "DISCONNECTED"
    assert hass.states.get(connected_entity.entity_id).state == "off"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_missing_floor_return_and_compressor_do_not_trigger_fallback(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    hass.states.async_remove("sensor.floor_return")
    hass.states.async_remove("sensor.comp_actual_freq")
    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_noncore")
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]

    assert runtime.watchdog.state == "CONNECTED"
    assert runtime.watchdog.episode is None
    assert calls == []
    assert fake.posted[-1]["sensors"]["t_ret_fh"] is None
    assert fake.posted[-1]["sensors"]["comp_freq_hz"] is None
    assert fake.posted[-1]["sensors"]["comp_target_freq_hz"] == 45.0


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_missing_floor_supply_does_not_trigger_fallback(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    hass.states.async_remove("sensor.floor_supply")
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_floor_supply")
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]

    assert runtime.watchdog.state == "CONNECTED"
    assert runtime.watchdog.episode is None
    assert fake.posted[-1]["sensors"]["t_sup_fh"] is None
    assert fake.posted[-1]["sensors"]["t_sup_hp"] == 35.2


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_diagnostics_redacts_bridge_token(hass, base_config: dict) -> None:
    await _set_states(hass)
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_diag")
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    serialized = json.dumps(diagnostics, ensure_ascii=False, default=str)
    assert base_config["bridge_token"] not in serialized
    assert diagnostics["entry"]["data"]["bridge_token"] == "**REDACTED**"
    assert diagnostics["runtime"]["state"] == "CONNECTED"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_update_reloads_with_new_safety_config(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_reload")
    old_runtime = entry.runtime_data
    old_fake = FakeBridgeClient.instances[-1]
    old_started_at = old_runtime.watchdog.started_at

    options = {key: base_config[key] for key in SAFETY_KEYS}
    options["poll_interval_sec"] = 30
    options["min_target_c"] = 26
    options["max_target_c"] = 39
    with (
        patch("custom_components.heatpump_bridge.BridgeClient", FakeBridgeClient),
        patch(
            "custom_components.heatpump_bridge.async_create_clientsession",
            AsyncMock(return_value=FakeSession()),
        ),
    ):
        hass.config_entries.async_update_entry(entry, options=options)
        await hass.async_block_till_done()

    assert old_fake.closed is True
    new_runtime = entry.runtime_data
    assert new_runtime is not old_runtime
    assert new_runtime.coordinator.config["poll_interval_sec"] == 30
    # An in-process options reload resumes the outage epoch rather than granting
    # a fresh full heartbeat timeout.
    assert new_runtime.watchdog.started_at == old_started_at
    assert new_runtime.coordinator.request_timeout_sec < 30
    assert new_runtime.watchdog.episode is None
    registry_entries = [
        item
        for item in er.async_get(hass).entities.values()
        if item.config_entry_id == entry.entry_id
    ]
    assert len(registry_entries) == 8


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_active_episode_restored_from_store_without_duplicate_safe_command(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)

    entry_id = "bridge_entry_restore"
    episode = SafeEpisode(
        active=True,
        reason_code="heartbeat_timeout",
        detail="超过 300 秒未收到成功心跳",
        started_at=dt_util.utcnow() - timedelta(seconds=400),
        trigger="heartbeat",
        effective_outdoor_c=0.0,
        outdoor_source="default",
        safe_target_c=33,
        command_applied=True,
        notification_id=f"heatpump_bridge_safe_fallback_{entry_id}",
        notify_attempted=True,
    )
    store = BridgeStore(hass, entry_id)
    await store.async_save(
        {
            "version": 1,
            "updated_at": dt_util.utcnow().isoformat(),
            "last_success_at": (dt_util.utcnow() - timedelta(seconds=400)).isoformat(),
            "last_applied_command_id": 41,
            "episode": episode.to_dict(),
        }
    )

    entry = await _setup_entry(
        hass,
        base_config,
        entry_id=entry_id,
        initial_error=BridgeConnectionError(),
    )
    runtime = entry.runtime_data
    assert runtime is not None
    assert runtime.watchdog.state == "SAFE_FALLBACK"
    assert runtime.watchdog.episode is not None and runtime.watchdog.episode.active
    assert runtime.watchdog.last_applied_command_id == 41
    assert calls == []  # 重启恢复 active episode 不重复下发安全目标

    registry_entries = [
        item
        for item in er.async_get(hass).entities.values()
        if item.config_entry_id == entry.entry_id
    ]
    state_entity = next(
        item for item in registry_entries if item.unique_id.endswith("_state")
    )
    fallback_entity = next(
        item
        for item in registry_entries
        if item.unique_id.endswith("_safe_fallback_active")
    )
    assert hass.states.get(state_entity.entity_id).state == "SAFE_FALLBACK"
    assert hass.states.get(fallback_entity.entity_id).state == "on"
    fake = FakeBridgeClient.instances[-1]
    assert fake.posted[-1]["last_applied_command_id"] == 41


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_coordinator_fallback_uses_snapshot_baseline_and_one_step(
    hass, base_config: dict
) -> None:
    """完整路径：续期心跳失败时，快照中的 climate 目标作为基线，只走 1°C。"""
    await _set_states(hass)  # climate 目标 32°C，备用室外 4.5°C
    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    async def notify_handler(call):
        return None

    hass.services.async_register("climate", "set_temperature", set_temperature)
    hass.services.async_register("notify", "test_phone", notify_handler)

    entry = await _setup_entry(
        hass,
        base_config,
        entry_id="bridge_entry_fallback_wiring",
    )
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]
    assert runtime.watchdog.state == "CONNECTED"
    assert runtime.coordinator.writes_allowed is True

    # 先取得 ACTIVE_CONTROL 模式，再模拟超过 heartbeat_timeout 的断联。
    runtime.watchdog._started_at = dt_util.utcnow() - timedelta(seconds=301)
    runtime.watchdog._last_success_at = dt_util.utcnow() - timedelta(seconds=301)
    fake.errors.append(BridgeConnectionError())
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()

    # 4.5°C 曲线目标 31°C；快照基线 32°C；单步允许 [31,33]，实际 31。
    assert calls == [{"entity_id": "climate.living_heatpump", "temperature": 31}]
    assert runtime.coordinator.data.state == "SAFE_FALLBACK"
    episode = runtime.watchdog.episode
    assert episode is not None and episode.active
    assert episode.baseline_target_c == 32.0
    assert episode.curve_target_c == 31
    assert episode.safe_target_c == 31

    # 同一 episode 内不重复下发。
    fake.errors.append(BridgeConnectionError())
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert calls == [{"entity_id": "climate.living_heatpump", "temperature": 31}]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_exit_notify_service_failure_is_returned_not_raised(hass) -> None:
    async def failing_notify(call):
        raise RuntimeError("notify down")

    hass.services.async_register("notify", "test_phone", failing_notify)
    notifier = BridgeNotifier(hass, "notif_exit_failure", "notify.test_phone")
    episode = SafeEpisode(
        active=False,
        reason_code="heartbeat_timeout",
        detail="超过 300 秒未收到成功心跳",
        started_at=utc(2026, 1, 2, 12),
        trigger="heartbeat",
        safe_target_c=33,
        command_applied=True,
        ended_at=utc(2026, 1, 2, 12, 5),
    )
    assert await notifier.async_send_exit_notify(episode) == "RuntimeError"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_notification_explains_step_bounds_conflict(hass, monkeypatch) -> None:
    created: list[dict] = []

    def fake_create(hass_, message, title=None, notification_id=None):
        created.append({"message": message, "title": title})

    monkeypatch.setattr(
        "custom_components.heatpump_bridge.notifier.persistent_notification.async_create",
        fake_create,
    )
    notifier = BridgeNotifier(hass, "notif_step_conflict", None)
    episode = SafeEpisode(
        active=True,
        reason_code="heartbeat_timeout",
        detail="超过 300 秒未收到成功心跳",
        started_at=utc(2026, 1, 2, 12),
        trigger="heartbeat",
        effective_outdoor_c=-5.0,
        outdoor_source="fallback_entity",
        safe_target_c=None,
        baseline_target_c=20.0,
        curve_target_c=35,
        command_error="step_bounds_unreachable",
    )
    await notifier.async_create_notification(episode)
    assert len(created) == 1
    assert "step_bounds_unreachable" in created[0]["message"]
    assert "本地硬限幅区间与基线±1°C区间没有共同整数" in created[0]["message"]
    assert "未下发安全命令" in created[0]["message"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_echo_probe_and_restore_are_normal_writes_without_watchdog_effects(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    calls: list[dict] = []
    fail_next = False

    async def set_temperature(call):
        calls.append(dict(call.data))
        if fail_next:
            raise RuntimeError("device offline")

    hass.services.async_register("climate", "set_temperature", set_temperature)

    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_echo")
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]
    assert runtime.watchdog.state == "CONNECTED"
    assert runtime.watchdog.episode is None

    # echo_probe：普通温度写入，watchdog 状态不变。
    fake.responses.append(
        _default_response(command=_command(201, 31, command_type="echo_probe"))
    )
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert calls == [{"entity_id": "climate.living_heatpump", "temperature": 31}]
    assert runtime.watchdog.state == "CONNECTED"
    assert runtime.watchdog.episode is None
    assert runtime.executor.last_applied_command_id == 201
    assert (await runtime.store.async_load())["last_applied_command_id"] == 201

    # echo_restore：同一白名单服务、正常 ACK。
    fake.responses.append(
        _default_response(command=_command(202, 32, command_type="echo_restore"))
    )
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert calls[-1] == {"entity_id": "climate.living_heatpump", "temperature": 32}
    assert runtime.watchdog.state == "CONNECTED"
    assert runtime.watchdog.episode is None
    assert runtime.executor.last_applied_command_id == 202
    assert (await runtime.store.async_load())["last_applied_command_id"] == 202

    # 重复的 probe ID 幂等：不重复调用、不 ACK 旧 ID。
    fake.responses.append(
        _default_response(command=_command(201, 31, command_type="echo_probe"))
    )
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(calls) == 2
    assert runtime.coordinator.data.last_command.outcome == "duplicate"
    assert runtime.executor.last_applied_command_id == 202

    # probe 服务调用失败：不 ACK、不触发安全兜底、不改变 watchdog 状态。
    fail_next = True
    fake.responses.append(
        _default_response(command=_command(203, 31, command_type="echo_probe"))
    )
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(calls) == 3
    assert runtime.coordinator.data.last_command.outcome == "failed"
    assert runtime.executor.last_applied_command_id == 202
    assert runtime.watchdog.state == "CONNECTED"
    assert runtime.watchdog.episode is None
    assert (await runtime.store.async_load())["last_applied_command_id"] == 202

    # 未知类型：不调用服务、不 ACK、不改变 watchdog 状态。
    fail_next = False
    fake.responses.append(
        _default_response(command=_command(204, 30, command_type="set_mode"))
    )
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(calls) == 3
    assert runtime.coordinator.data.last_command.outcome == "rejected"
    assert runtime.executor.last_applied_command_id == 202
    assert runtime.watchdog.state == "CONNECTED"
    assert runtime.watchdog.episode is None
    assert (await runtime.store.async_load())["last_applied_command_id"] == 202


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_unload_entry_without_runtime_data_does_not_raise(hass) -> None:
    """HA may unload an entry before setup assigned runtime_data (e.g. teardown
    after a mocked/failed setup); cleanup must use getattr, not direct access."""
    from custom_components.heatpump_bridge import async_unload_entry

    entry = MockConfigEntry(
        domain=DOMAIN, title="WarmthPilot 热泵桥接", data={}, entry_id="no_runtime"
    )
    entry.add_to_hass(hass)
    assert await async_unload_entry(hass, entry) is True


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_repeated_unchanged_readings_stay_fresh_via_last_reported(
    hass, base_config: dict
) -> None:
    """A sensor that reports the same value every poll is fresh, not stale.

    HA updates last_updated only when the state actually changes and advances
    last_reported on every report. The bridge must not turn an unchanged supply
    temperature into SENSOR_FAULT/SAFE_FALLBACK after sensor_timeout_sec.
    """
    now = dt_util.utcnow()
    old = now - timedelta(seconds=base_config["sensor_timeout_sec"] + 100)
    # First report with an old timestamp, then re-report the identical value now.
    hass.states.async_set("sensor.supply", "35.2", timestamp=old.timestamp())
    hass.states.async_set("sensor.supply", "35.2", timestamp=now.timestamp())
    state = hass.states.get("sensor.supply")
    assert state.last_updated == old
    assert state.last_reported >= now

    # Remaining entities are fresh.
    for entity_id in (
        "sensor.return",
        "sensor.floor_supply",
        "sensor.floor_return",
        "sensor.indoor",
        "sensor.indoor_bedroom",
        "sensor.comp_actual_freq",
        "sensor.comp_target_freq",
        "sensor.outdoor_fallback",
    ):
        hass.states.async_set(entity_id, "20", timestamp=now.timestamp())
    hass.states.async_set(
        "climate.living_heatpump",
        "heat",
        {"temperature": 32, "supported_features": 1},
        timestamp=now.timestamp(),
    )

    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_reported")
    runtime = entry.runtime_data
    assert runtime.watchdog.state == "CONNECTED"
    assert runtime.watchdog.episode is None
    fake = FakeBridgeClient.instances[-1]
    assert fake.posted[-1]["ages"]["t_sup_hp"] <= 1


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_climate_service_uses_ha_temperature_unit(hass) -> None:
    """The bridge contract is Celsius; HA's climate service uses HA's unit."""
    from homeassistant.const import UnitOfTemperature
    from homeassistant.util.unit_conversion import TemperatureConverter
    from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

    from custom_components.heatpump_bridge.climate_service import (
        ClimateTargetService,
    )

    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    service = ClimateTargetService(hass, "climate.living_heatpump")

    await service.async_set_temperature(31)
    assert calls[-1] == {
        "entity_id": "climate.living_heatpump",
        "temperature": 31,
    }

    hass.config.units = US_CUSTOMARY_SYSTEM
    await service.async_set_temperature(31)
    expected = TemperatureConverter.convert(
        31, UnitOfTemperature.CELSIUS, UnitOfTemperature.FAHRENHEIT
    )
    assert abs(calls[-1]["temperature"] - expected) < 1e-6


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_server_hold_fsm_suppresses_pending_command(
    hass, base_config: dict
) -> None:
    """A pending command delivered during DEFROST/SENSOR_FAULT/MANUAL hold must
    not be executed; the server may still return it while the FSM freezes control."""
    await _set_states(hass)
    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_hold")
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]

    for fsm in ("DEFROST_LOCK", "SENSOR_FAULT_HOLD", "MANUAL_OVERRIDE_PAUSED"):
        fake.responses.append(
            _default_response(command=_command(100, 31), fsm_state=fsm)
        )
        await runtime.coordinator.async_refresh()
        await hass.async_block_till_done()
        assert calls == [], fsm
        assert runtime.coordinator.data.last_command.outcome == "suppressed"
        assert runtime.coordinator.data.last_command.error is not None
        assert fsm in runtime.coordinator.data.last_command.error


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_data_collection_control_command_is_suppressed(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_observe")
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]

    fake.responses.append(
        _default_response(
            command=_command(101, 31),
            run_mode="DATA_COLLECTION",
            fsm_state="OBSERVE_ONLY",
        )
    )
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert calls == []
    assert runtime.coordinator.data.last_command.outcome == "suppressed"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_command_step_larger_than_one_celsius_is_suppressed(
    hass, base_config: dict
) -> None:
    """Cloud readback can lag behind the server's last command; enforce the
    hardware redline against the target reported in this snapshot."""
    await _set_states(hass)  # climate reports 32°C
    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_step")
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]

    fake.responses.append(_default_response(command=_command(102, 30)))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert calls == []
    assert runtime.coordinator.data.last_command.outcome == "suppressed"
    assert "超过" in runtime.coordinator.data.last_command.error

    # A one-step command is still accepted.
    fake.responses.append(_default_response(command=_command(103, 31)))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert calls == [{"entity_id": "climate.living_heatpump", "temperature": 31}]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_unload_gate_blocks_inflight_command(hass, base_config: dict) -> None:
    """The unloading gate must be closed before platform teardown starts."""
    await _set_states(hass)
    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_unloading")
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]

    runtime.coordinator.begin_unload()
    fake.responses.append(_default_response(command=_command(300, 31)))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert calls == []
    runtime.coordinator.cancel_unload()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_server_epoch_change_resets_command_id_dedup(
    hass, base_config: dict
) -> None:
    """A server restart/DB reset may restart command IDs at 1; the persisted
    server_instance_id epoch prevents permanently treating them as duplicates."""
    await _set_states(hass)
    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_epoch")
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]

    fake.responses.append(_default_response(command=_command(400, 31)))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert runtime.executor.last_applied_command_id == 400

    fake.responses.append(
        _default_response(
            command=_command(1, 31),
            server_instance_id="new-server-epoch",
        )
    )
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert len(calls) == 2
    assert runtime.executor.last_applied_command_id == 1
    assert runtime.watchdog.server_instance_id == "new-server-epoch"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_auth_failure_starts_reauth_flow(hass, base_config: dict) -> None:
    await _set_states(hass)
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_reauth_start")
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]

    started = []
    entry.async_start_reauth_if_available = lambda hass_: started.append(True)
    fake.errors.append(BridgeAuthError(401))
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert started == [True]
    assert runtime.coordinator.data.state == "CONFIG_ERROR"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_setup_does_not_wait_for_initial_bridge_poll(
    hass, base_config: dict
) -> None:
    """HA entry setup must return before the first bridge POST completes."""
    await _set_states(hass)
    gate = asyncio.Event()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="WarmthPilot 热泵桥接",
        data=base_config,
        options={},
        entry_id="bridge_entry_nonblocking",
    )
    entry.add_to_hass(hass)
    original = FakeBridgeClient.async_post_snapshot

    async def blocked_post(self, payload: dict) -> BridgeResponse:
        await gate.wait()
        return await original(self, payload)

    try:
        with (
            patch("custom_components.heatpump_bridge.BridgeClient", FakeBridgeClient),
            patch(
                "custom_components.heatpump_bridge.async_create_clientsession",
                AsyncMock(return_value=FakeSession()),
            ),
            patch.object(FakeBridgeClient, "async_post_snapshot", blocked_post),
        ):
            assert await asyncio.wait_for(
                hass.config_entries.async_setup(entry.entry_id), timeout=2
            )
            runtime = entry.runtime_data
            assert runtime is not None
            assert runtime.coordinator.data is None
            gate.set()
            await hass.async_block_till_done()
    finally:
        gate.set()
    assert entry.runtime_data.coordinator.data is not None


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_no_fallback_before_active_control_mode(hass, base_config: dict) -> None:
    """Unknown/DATA_COLLECTION mode must never trigger a local write."""
    await _set_states(hass)
    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    entry = await _setup_entry(
        hass,
        base_config,
        entry_id="bridge_entry_observe_fallback",
        initial_error=BridgeConnectionError(),
    )
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]
    assert runtime.coordinator.writes_allowed is False
    runtime.watchdog._started_at = dt_util.utcnow() - timedelta(seconds=301)
    fake.errors.append(BridgeConnectionError())
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert calls == []
    assert runtime.coordinator.data.state == "DISCONNECTED"
    assert runtime.watchdog.episode is None


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_observe_mode_suppresses_control_and_echo_commands(
    hass, base_config: dict
) -> None:
    """Main program DATA_COLLECTION is mirrored as observe in HA; no writes."""
    await _set_states(hass)
    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    entry = await _setup_entry(hass, base_config, entry_id="bridge_entry_observe")
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]
    assert runtime.coordinator.writes_allowed is True

    for index, command_type in enumerate(("control", "echo_probe", "echo_restore")):
        fake.responses.append(
            _default_response(
                command=CommandData(
                    id=50 + index,
                    type=command_type,
                    target_temp_c=31,
                    reason_code="test",
                    reason="observe test",
                    issued_at=dt_util.utcnow() - timedelta(seconds=1),
                    expires_at=dt_util.utcnow() + timedelta(seconds=60),
                ),
                run_mode="DATA_COLLECTION",
                fsm_state="OBSERVE_ONLY",
            )
        )
        await runtime.coordinator.async_refresh()
        await hass.async_block_till_done()

    assert calls == []
    assert runtime.executor.last_applied_command_id is None
    assert runtime.coordinator.writes_allowed is False
    assert runtime.coordinator.effective_mode == "OBSERVE"
    assert runtime.coordinator.data.server_run_mode == "DATA_COLLECTION"
    assert runtime.coordinator.data.last_command.outcome == "suppressed"
    state = hass.states.get("sensor.warmthpilot_re_beng_qiao_jie_bridge_state")
    assert state is not None
    assert state.attributes["effective_mode"] == "OBSERVE"
    assert state.attributes["writes_allowed"] is False
    status = fake.posted[-1]["ha_status"]
    assert status["force_observe"] is False
    assert status["effective_mode"] == "OBSERVE"
    assert status["writes_allowed"] is False
    assert status["mode_reason"] == "data_collection"
    assert status["server_run_mode"] == "DATA_COLLECTION"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_force_observe_overrides_main_program_and_fallback(
    hass, base_config: dict
) -> None:
    """force_observe is a hard local override, even for active server mode."""
    await _set_states(hass)
    calls: list[dict] = []

    async def set_temperature(call):
        calls.append(dict(call.data))

    hass.services.async_register("climate", "set_temperature", set_temperature)
    entry = await _setup_entry(
        hass,
        {**base_config, CONF_FORCE_OBSERVE: True},
        entry_id="bridge_entry_force_observe",
    )
    runtime = entry.runtime_data
    fake = FakeBridgeClient.instances[-1]
    assert runtime.coordinator.force_observe is True
    assert runtime.coordinator.writes_allowed is False
    assert runtime.coordinator.effective_mode == "OBSERVE"
    assert runtime.coordinator.mode_reason == "force_observe"
    assert fake.posted[-1]["ha_status"]["force_observe"] is True

    fake.responses.append(
        _default_response(command=_command(60, 31), run_mode="ACTIVE_CONTROL")
    )
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert calls == []
    assert runtime.executor.last_applied_command_id is None

    # Even a last-active main program cannot enable the local fallback.
    runtime.watchdog._started_at = dt_util.utcnow() - timedelta(seconds=301)
    runtime.watchdog._last_success_at = dt_util.utcnow() - timedelta(seconds=301)
    fake.errors.append(BridgeConnectionError())
    await runtime.coordinator.async_refresh()
    await hass.async_block_till_done()
    assert calls == []
    assert runtime.watchdog.episode is None
