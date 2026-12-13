"""安全看门狗纯单元测试：阈值、episode 一次性、重启、恢复、室外来源。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from conftest import FakeNotifier, FakeServiceCaller, MemoryStore, utc

from custom_components.heatpump_bridge.const import (
    CORE_SENSOR_FIELDS,
    STATE_CONFIG_ERROR,
    STATE_CONNECTED,
    STATE_DISCONNECTED,
    STATE_SAFE_FALLBACK,
    STATE_SENSOR_FAULT,
)
from custom_components.heatpump_bridge.errors import ErrorKind
from custom_components.heatpump_bridge.models import (
    CoreSensorHealth,
    OutdoorCache,
    SafeEpisode,
)
from custom_components.heatpump_bridge.watchdog import SafeWatchdog


def _healthy_core(now, age: int = 0) -> dict[str, CoreSensorHealth]:
    return {
        field: CoreSensorHealth(
            available=True,
            age_sec=age,
            changed_at=now - timedelta(seconds=age),
        )
        for field in CORE_SENSOR_FIELDS
    }


def _invalid_core(
    now, field: str, *, changed_at=None, age_sec: int | None = None
) -> dict[str, CoreSensorHealth]:
    health = _healthy_core(now)
    health[field] = CoreSensorHealth(
        available=False,
        age_sec=age_sec,
        changed_at=changed_at,
    )
    return health


def _make_watchdog(
    config: dict[str, Any],
    store: MemoryStore,
    service: FakeServiceCaller,
    notifier: FakeNotifier | None = None,
) -> tuple[SafeWatchdog, FakeNotifier]:
    notifier = notifier or FakeNotifier(has_notify_service=True)
    watchdog = SafeWatchdog(
        config,
        store=store,
        service_caller=service,
        notifier=notifier,
        notification_id=notifier.notification_id,
    )
    return watchdog, notifier


async def _evaluate(
    watchdog: SafeWatchdog,
    now,
    *,
    heartbeat_success: bool = True,
    error: ErrorKind | None = None,
    core: dict[str, CoreSensorHealth] | None = None,
    climate_readable: bool = True,
    cache: OutdoorCache | None = None,
    fallback: float | None = None,
    reported_target_c: float | None = 33.0,
    allow_writes: bool = True,
) -> str:
    return await watchdog.async_evaluate(
        now,
        heartbeat_success=heartbeat_success,
        heartbeat_error=error,
        core_health=core if core is not None else _healthy_core(now),
        climate_readable=climate_readable,
        outdoor_cache=cache,
        fallback_outdoor_c=fallback,
        reported_target_c=reported_target_c,
        allow_writes=allow_writes,
    )


@pytest.mark.asyncio
async def test_heartbeat_threshold_boundary_and_episode_one_shot(
    base_config: dict,
) -> None:
    t0 = utc(2026, 1, 2, 12)
    store = MemoryStore()
    service = FakeServiceCaller()
    watchdog, notifier = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0)

    assert (
        await _evaluate(watchdog, t0, heartbeat_success=False, error=ErrorKind.TIMEOUT)
        == STATE_DISCONNECTED
    )
    assert service.calls == []

    # 恰好等于阈值不触发（设计使用“超过”）。
    assert (
        await _evaluate(
            watchdog,
            t0 + timedelta(seconds=300),
            heartbeat_success=False,
            error=ErrorKind.TIMEOUT,
        )
        == STATE_DISCONNECTED
    )
    assert service.calls == []

    assert (
        await _evaluate(
            watchdog,
            t0 + timedelta(seconds=301),
            heartbeat_success=False,
            error=ErrorKind.TIMEOUT,
        )
        == STATE_SAFE_FALLBACK
    )
    assert service.calls == [33]  # default 0°C -> 33°C，落在 25..38
    assert len(notifier.created) == 1
    assert len(notifier.notified) == 1
    episode = watchdog.episode
    assert episode is not None and episode.active and episode.safe_target_c == 33
    assert store.data is not None and store.data["episode"]["active"] is True
    assert store.data["episode"]["notify_attempted"] is True

    # 同一 episode 后续轮询绝不重复下发或重复通知。
    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=302),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
    )
    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=600),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
    )
    assert service.calls == [33]
    assert len(notifier.created) == 1
    assert len(notifier.notified) == 1
    assert watchdog.state == STATE_SAFE_FALLBACK


@pytest.mark.asyncio
@pytest.mark.parametrize("field", CORE_SENSOR_FIELDS)
async def test_each_core_sensor_triggers_after_sensor_timeout(
    base_config: dict, field: str
) -> None:
    t0 = utc(2026, 1, 2, 12)
    store = MemoryStore()
    service = FakeServiceCaller()
    watchdog, notifier = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0)

    invalid = _invalid_core(t0, field, changed_at=t0)
    # 单次 unknown 抖动：状态显示 SENSOR_FAULT，但不触发安全曲线。
    assert await _evaluate(watchdog, t0, core=invalid) == STATE_SENSOR_FAULT
    assert service.calls == []

    # 未超过 sensor_timeout 仍不触发。
    assert (
        await _evaluate(watchdog, t0 + timedelta(seconds=300), core=invalid)
        == STATE_SENSOR_FAULT
    )
    assert service.calls == []

    assert (
        await _evaluate(watchdog, t0 + timedelta(seconds=301), core=invalid)
        == STATE_SAFE_FALLBACK
    )
    assert service.calls == [33]
    assert len(notifier.created) == 1


@pytest.mark.asyncio
async def test_floor_and_compressor_missing_do_not_trigger(base_config: dict) -> None:
    """看门狗只接收核心健康度；非核心缺失应表现为数据缺失而非核心故障。"""
    t0 = utc(2026, 1, 2, 12)
    watchdog, _notifier = _make_watchdog(
        base_config, MemoryStore(), FakeServiceCaller()
    )
    await watchdog.async_initialize(t0)
    # 核心全部健康 + 心跳成功；即使快照中 floor/comp 缺失，也不会触发。
    for step in (0, 100, 301, 1000):
        state = await _evaluate(
            watchdog,
            t0 + timedelta(seconds=step),
            heartbeat_success=True,
            core=_healthy_core(t0 + timedelta(seconds=step)),
        )
        assert state == STATE_CONNECTED
    assert watchdog.episode is None
    assert _notifier.created == []


@pytest.mark.asyncio
async def test_stale_but_available_core_value_triggers(base_config: dict) -> None:
    t0 = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    watchdog, _ = _make_watchdog(base_config, MemoryStore(), service)
    await watchdog.async_initialize(t0)
    core = _healthy_core(t0)
    core["t_ret_hp"] = CoreSensorHealth(available=True, age_sec=301, changed_at=t0)
    assert await _evaluate(watchdog, t0, core=core) == STATE_SAFE_FALLBACK
    assert service.calls == [33]


@pytest.mark.asyncio
async def test_restart_restores_active_episode_without_duplicate_command(
    base_config: dict,
) -> None:
    t0 = utc(2026, 1, 2, 12)
    store = MemoryStore()
    service = FakeServiceCaller()
    watchdog, _notifier = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0)
    await _evaluate(watchdog, t0, heartbeat_success=False, error=ErrorKind.TIMEOUT)
    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=301),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
        fallback=-5.0,
        reported_target_c=31.0,
    )
    # 曲线目标 35，基线 31，单步后只允许下发 32。
    assert service.calls == [32]
    active_snapshot = store.data
    assert active_snapshot is not None
    assert active_snapshot["episode"]["safe_target_c"] == 32
    assert active_snapshot["episode"]["baseline_target_c"] == 31.0
    assert active_snapshot["episode"]["curve_target_c"] == 35

    # 模拟 HA 重启：同一 Store，新实例；不得再次下发安全目标或 notify。
    service2 = FakeServiceCaller()
    notifier2 = FakeNotifier(has_notify_service=True)
    watchdog2, _ = _make_watchdog(base_config, store, service2, notifier2)
    await watchdog2.async_initialize(t0 + timedelta(seconds=400))
    assert watchdog2.state == STATE_SAFE_FALLBACK
    assert watchdog2.episode is not None and watchdog2.episode.active
    assert service2.calls == []
    assert len(notifier2.restored) == 1
    assert notifier2.notified == []

    # 已恢复执行过的 episode 仍在同一次评估中保持无重复；恢复条件满足才退出。
    assert (
        await _evaluate(
            watchdog2,
            t0 + timedelta(seconds=401),
            heartbeat_success=True,
            core=_healthy_core(t0 + timedelta(seconds=401)),
            climate_readable=True,
        )
        == STATE_CONNECTED
    )
    assert service2.calls == []
    assert len(notifier2.dismissed) == 1
    assert len(notifier2.exit_notified) == 1
    assert notifier2.notified == []
    assert watchdog2.episode is not None and watchdog2.episode.active is False


@pytest.mark.asyncio
async def test_recovery_requires_heartbeat_sensors_and_readable_climate(
    base_config: dict,
) -> None:
    t0 = utc(2026, 1, 2, 12)
    store = MemoryStore()
    service = FakeServiceCaller()
    watchdog, notifier = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0)
    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=301),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
    )
    assert watchdog.state == STATE_SAFE_FALLBACK
    assert service.calls == [33]

    later = t0 + timedelta(seconds=400)
    # 1) 心跳成功但核心传感器不新鲜 -> 保持。
    assert (
        await _evaluate(
            watchdog,
            later,
            heartbeat_success=True,
            core=_healthy_core(later, age=301),
            climate_readable=True,
        )
        == STATE_SAFE_FALLBACK
    )
    # 2) 心跳失败但传感器与 climate 可读 -> 保持。
    assert (
        await _evaluate(
            watchdog,
            later,
            heartbeat_success=False,
            error=ErrorKind.TIMEOUT,
            core=_healthy_core(later),
            climate_readable=True,
        )
        == STATE_SAFE_FALLBACK
    )
    # 3) 心跳成功、传感器新鲜，但 climate 不可读 -> 保持。
    assert (
        await _evaluate(
            watchdog,
            later,
            heartbeat_success=True,
            core=_healthy_core(later),
            climate_readable=False,
        )
        == STATE_SAFE_FALLBACK
    )
    # 4) 同时满足 -> 退出；不调用服务、不恢复旧目标。
    assert (
        await _evaluate(
            watchdog,
            later,
            heartbeat_success=True,
            core=_healthy_core(later),
            climate_readable=True,
        )
        == STATE_CONNECTED
    )
    assert service.calls == [33]
    assert len(notifier.dismissed) == 1
    assert len(notifier.exit_notified) == 1
    assert watchdog.episode is not None and watchdog.episode.active is False
    assert store.data is not None and store.data["episode"]["active"] is False


@pytest.mark.asyncio
async def test_outdoor_source_priority_server_cache(base_config: dict) -> None:
    t0 = utc(2026, 1, 2, 12)
    now = t0 + timedelta(seconds=301)
    service = FakeServiceCaller()
    watchdog, _ = _make_watchdog(base_config, MemoryStore(), service)
    await watchdog.async_initialize(t0)
    cache = OutdoorCache(
        t_out_c=10.0, fetched_at=now - timedelta(seconds=60), stale=False
    )
    await _evaluate(
        watchdog,
        now,
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
        cache=cache,
        fallback=2.0,
        reported_target_c=29.0,
    )
    assert service.calls == [29]  # 10°C -> 29°C，基线相同，直接使用
    assert watchdog.episode is not None
    assert watchdog.episode.outdoor_source == "server_cache"
    assert watchdog.episode.effective_outdoor_c == 10.0
    assert watchdog.episode.curve_target_c == 29
    assert watchdog.episode.baseline_target_c == 29.0


@pytest.mark.asyncio
async def test_outdoor_source_priority_fallback_and_default(base_config: dict) -> None:
    t0 = utc(2026, 1, 2, 12)
    now = t0 + timedelta(seconds=301)

    service = FakeServiceCaller()
    watchdog, _ = _make_watchdog(base_config, MemoryStore(), service)
    await watchdog.async_initialize(t0)
    expired = OutdoorCache(
        t_out_c=10.0, fetched_at=now - timedelta(seconds=1801), stale=False
    )
    await _evaluate(
        watchdog,
        now,
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
        cache=expired,
        fallback=2.0,
        reported_target_c=32.0,
    )
    assert service.calls == [32]  # 2°C -> 32.2 -> 32，基线相同
    assert watchdog.episode is not None
    assert watchdog.episode.outdoor_source == "fallback_entity"

    service2 = FakeServiceCaller()
    watchdog2, _ = _make_watchdog(base_config, MemoryStore(), service2)
    await watchdog2.async_initialize(t0)
    await _evaluate(
        watchdog2,
        now,
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
        cache=None,
        fallback=None,
        reported_target_c=33.0,
    )
    assert service2.calls == [33]  # default 0 -> 33，基线相同
    assert watchdog2.episode is not None
    assert watchdog2.episode.outdoor_source == "default"


@pytest.mark.asyncio
async def test_config_error_state_then_fallback_and_recovery(base_config: dict) -> None:
    t0 = utc(2026, 1, 2, 12)
    store = MemoryStore()
    service = FakeServiceCaller()
    watchdog, notifier = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0)

    assert (
        await _evaluate(watchdog, t0, heartbeat_success=False, error=ErrorKind.AUTH)
        == STATE_CONFIG_ERROR
    )
    # 401 不阻止断联计时；超时后仍进入本地安全兜底。
    assert (
        await _evaluate(
            watchdog,
            t0 + timedelta(seconds=301),
            heartbeat_success=False,
            error=ErrorKind.AUTH,
        )
        == STATE_SAFE_FALLBACK
    )
    assert service.calls == [33]
    # 成功心跳恢复配置错误，并只在恢复条件全部满足时退出。
    later = t0 + timedelta(seconds=302)
    assert (
        await _evaluate(
            watchdog, later, heartbeat_success=True, core=_healthy_core(later)
        )
        == STATE_CONNECTED
    )
    assert notifier.dismissed
    assert len(notifier.exit_notified) == 1


@pytest.mark.asyncio
async def test_safe_service_failure_keeps_episode_and_alerts_once(
    base_config: dict,
) -> None:
    t0 = utc(2026, 1, 2, 12)
    store = MemoryStore()
    service = FakeServiceCaller()
    service.fail = True
    watchdog, notifier = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0)

    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=301),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
    )
    assert watchdog.state == STATE_SAFE_FALLBACK
    episode = watchdog.episode
    assert episode is not None and episode.active
    assert episode.command_applied is False
    assert episode.command_error == "RuntimeError"
    assert len(notifier.created) == 1
    assert len(notifier.notified) == 1
    assert store.data is not None and store.data["episode"]["command_applied"] is False

    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=302),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
    )
    assert service.calls == [33]
    assert len(notifier.notified) == 1


@pytest.mark.asyncio
async def test_store_save_failure_is_retried(base_config: dict) -> None:
    t0 = utc(2026, 1, 2, 12)
    store = MemoryStore()
    store.fail_save = True
    service = FakeServiceCaller()
    watchdog, notifier = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0)
    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=301),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
    )
    assert watchdog.persist_error == "OSError"
    assert store.data is None
    assert len(notifier.created) == 1

    store.fail_save = False
    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=302),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
    )
    assert watchdog.persist_error is None
    assert store.data is not None
    assert store.data["episode"]["active"] is True


@pytest.mark.asyncio
async def test_optional_notify_absent_only_creates_persistent_notification(
    base_config: dict,
) -> None:
    t0 = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    notifier = FakeNotifier(has_notify_service=False)
    watchdog, _ = _make_watchdog(base_config, MemoryStore(), service, notifier)
    await watchdog.async_initialize(t0)
    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=301),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
    )
    assert len(notifier.created) == 1
    assert notifier.notified == []
    assert notifier.exit_notified == []


@pytest.mark.asyncio
async def test_episode_history_kept_for_diagnostics(base_config: dict) -> None:
    t0 = utc(2026, 1, 2, 12)
    watchdog, notifier = _make_watchdog(base_config, MemoryStore(), FakeServiceCaller())
    await watchdog.async_initialize(t0)
    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=301),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
    )
    later = t0 + timedelta(seconds=302)
    await _evaluate(watchdog, later, heartbeat_success=True, core=_healthy_core(later))
    episode = watchdog.episode
    assert isinstance(episode, SafeEpisode)
    assert episode.active is False
    assert episode.safe_target_c == 33
    assert episode.curve_target_c == 33
    assert episode.baseline_target_c == 33.0
    assert watchdog.last_episode_outdoor == (0.0, "default")
    assert len(notifier.exit_notified) == 1


@pytest.mark.asyncio
async def test_last_applied_command_id_persists_across_restart(
    base_config: dict,
) -> None:
    t0 = utc(2026, 1, 2, 12)
    store = MemoryStore()
    service = FakeServiceCaller()
    watchdog, _ = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0)
    await watchdog.async_record_applied_command(41, t0)
    assert store.data is not None
    assert store.data["last_applied_command_id"] == 41

    new_watchdog, _ = _make_watchdog(base_config, store, FakeServiceCaller())
    await new_watchdog.async_initialize(t0 + timedelta(seconds=10))
    assert new_watchdog.last_applied_command_id == 41


@pytest.mark.asyncio
async def test_unavailable_changed_at_refresh_does_not_reset_fault_timer(
    base_config: dict,
) -> None:
    """连续不可用期间即使 last_updated 被刷新，也必须按首次观察计时。"""
    t0 = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    watchdog, _ = _make_watchdog(base_config, MemoryStore(), service)
    await watchdog.async_initialize(t0)

    first = _invalid_core(t0, "t_sup_hp", changed_at=t0)
    assert await _evaluate(watchdog, t0, core=first) == STATE_SENSOR_FAULT

    # 实体仍不可用，但 last_updated 被刷新到 t0+200。
    refreshed = _invalid_core(
        t0 + timedelta(seconds=200), "t_sup_hp", changed_at=t0 + timedelta(seconds=200)
    )
    assert (
        await _evaluate(watchdog, t0 + timedelta(seconds=200), core=refreshed)
        == STATE_SENSOR_FAULT
    )
    # 距首次不可用已 301 秒，即使“刷新后年龄”只有 101 秒也必须触发。
    assert (
        await _evaluate(watchdog, t0 + timedelta(seconds=301), core=refreshed)
        == STATE_SAFE_FALLBACK
    )
    assert service.calls == [33]


@pytest.mark.asyncio
async def test_safe_fallback_step_limits_change_to_one_degree(
    base_config: dict,
) -> None:
    t0 = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    watchdog, notifier = _make_watchdog(base_config, MemoryStore(), service)
    await watchdog.async_initialize(t0)
    now = t0 + timedelta(seconds=301)

    # 室外 -5°C 的曲线目标是 35°C；基线 31°C，只允许向目标走 1°C。
    assert (
        await _evaluate(
            watchdog,
            now,
            heartbeat_success=False,
            error=ErrorKind.TIMEOUT,
            fallback=-5.0,
            reported_target_c=31.0,
        )
        == STATE_SAFE_FALLBACK
    )
    assert service.calls == [32]
    episode = watchdog.episode
    assert episode is not None
    assert episode.curve_target_c == 35
    assert episode.baseline_target_c == 31.0
    assert episode.safe_target_c == 32
    assert episode.command_applied is True
    assert len(notifier.created) == 1
    assert len(notifier.notified) == 1

    # 同一 episode 后续轮询不重复下发，即使基线/曲线不变。
    await _evaluate(
        watchdog,
        now + timedelta(seconds=15),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
        fallback=-5.0,
        reported_target_c=31.0,
    )
    assert service.calls == [32]
    assert len(notifier.created) == 1
    assert len(notifier.notified) == 1


@pytest.mark.asyncio
async def test_safe_fallback_uses_target_when_within_one_degree(
    base_config: dict,
) -> None:
    t0 = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    watchdog, _ = _make_watchdog(base_config, MemoryStore(), service)
    await watchdog.async_initialize(t0)
    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=301),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
        fallback=-5.0,
        reported_target_c=34.0,
    )
    assert service.calls == [35]
    assert watchdog.episode is not None
    assert watchdog.episode.curve_target_c == 35
    assert watchdog.episode.safe_target_c == 35


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "baseline",
    [None, float("nan"), float("inf"), float("-inf"), 1000.0, -1000.0],
)
async def test_safe_fallback_without_valid_baseline_does_not_write(
    base_config: dict, baseline: float | None
) -> None:
    t0 = utc(2026, 1, 2, 12)
    store = MemoryStore()
    service = FakeServiceCaller()
    watchdog, notifier = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0)
    now = t0 + timedelta(seconds=301)

    assert (
        await _evaluate(
            watchdog,
            now,
            heartbeat_success=False,
            error=ErrorKind.TIMEOUT,
            fallback=-5.0,
            reported_target_c=baseline,
        )
        == STATE_SAFE_FALLBACK
    )
    assert service.calls == []
    episode = watchdog.episode
    assert episode is not None and episode.active
    assert episode.safe_target_c is None
    assert episode.curve_target_c == 35
    assert episode.baseline_target_c is None
    assert episode.command_error == "baseline_unavailable"
    assert episode.command_applied is False
    assert episode.last_attempt_at is None
    assert "baseline_unavailable" in episode.detail
    assert len(notifier.created) == 1
    assert len(notifier.notified) == 1
    assert store.data is not None
    assert store.data["episode"]["command_error"] == "baseline_unavailable"

    # 基线不可用后即使下一轮出现基线，也不在同一 episode 内补发。
    await _evaluate(
        watchdog,
        now + timedelta(seconds=15),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
        fallback=-5.0,
        reported_target_c=31.0,
    )
    assert service.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "fallback", "baseline", "expected"),
    [
        ({"min_target_c": 25, "max_target_c": 28}, 15.0, 24.5, 25),
        ({"min_target_c": 30, "max_target_c": 38}, -5.0, 31.5, 32),
        ({"min_target_c": 32, "max_target_c": 38}, -5.0, 31.0, 32),
        ({}, -5.0, 31.0, 32),
        ({}, -5.0, 34.0, 35),
    ],
)
async def test_safe_fallback_selection_intersects_step_and_local_limits(
    base_config: dict,
    overrides: dict,
    fallback: float,
    baseline: float,
    expected: int,
) -> None:
    t0 = utc(2026, 1, 2, 12)
    config = {**base_config, **overrides}
    service = FakeServiceCaller()
    watchdog, _ = _make_watchdog(config, MemoryStore(), service)
    await watchdog.async_initialize(t0)
    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=301),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
        fallback=fallback,
        reported_target_c=baseline,
    )
    assert service.calls == [expected]
    episode = watchdog.episode
    assert episode is not None
    assert episode.safe_target_c == expected
    assert config["min_target_c"] <= expected <= config["max_target_c"]
    assert abs(expected - baseline) <= 1.0 + 1e-9


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "baseline", "curve_target"),
    [
        ({"min_target_c": 30, "max_target_c": 38}, 20.0, 35),
        ({"max_target_c": 34}, 40.0, 34),
    ],
)
async def test_safe_fallback_step_bounds_unreachable_has_no_command(
    base_config: dict,
    overrides: dict,
    baseline: float,
    curve_target: int,
) -> None:
    t0 = utc(2026, 1, 2, 12)
    config = {**base_config, **overrides}
    store = MemoryStore()
    service = FakeServiceCaller()
    watchdog, notifier = _make_watchdog(config, store, service)
    await watchdog.async_initialize(t0)
    now = t0 + timedelta(seconds=301)

    assert (
        await _evaluate(
            watchdog,
            now,
            heartbeat_success=False,
            error=ErrorKind.TIMEOUT,
            fallback=-5.0,
            reported_target_c=baseline,
        )
        == STATE_SAFE_FALLBACK
    )
    assert service.calls == []
    episode = watchdog.episode
    assert episode is not None and episode.active
    assert episode.safe_target_c is None
    assert episode.baseline_target_c == baseline
    assert episode.curve_target_c == curve_target
    assert episode.command_error == "step_bounds_unreachable"
    assert "step_bounds_unreachable" in episode.detail
    assert len(notifier.created) == 1
    assert len(notifier.notified) == 1
    assert store.data is not None
    assert store.data["episode"]["command_error"] == "step_bounds_unreachable"

    # 同一 episode 内不重试，即使下一轮约束可能变化。
    assert (
        await _evaluate(
            watchdog,
            now + timedelta(seconds=15),
            heartbeat_success=False,
            error=ErrorKind.TIMEOUT,
            fallback=-5.0,
            reported_target_c=baseline,
        )
        == STATE_SAFE_FALLBACK
    )
    assert service.calls == []


@pytest.mark.asyncio
async def test_exit_notify_failure_is_tolerated_once(base_config: dict) -> None:
    t0 = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    notifier = FakeNotifier(has_notify_service=True)
    notifier.notify_error = "OSError"
    watchdog, _ = _make_watchdog(base_config, MemoryStore(), service, notifier)
    await watchdog.async_initialize(t0)
    await _evaluate(
        watchdog,
        t0 + timedelta(seconds=301),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
    )
    later = t0 + timedelta(seconds=302)
    assert (
        await _evaluate(
            watchdog,
            later,
            heartbeat_success=True,
            core=_healthy_core(later),
            climate_readable=True,
        )
        == STATE_CONNECTED
    )
    assert len(notifier.exit_notified) == 1
    assert notifier.notify_error == "OSError"
    assert watchdog.episode is not None and watchdog.episode.active is False


@pytest.mark.asyncio
async def test_restored_old_last_success_does_not_trigger_on_startup(
    base_config: dict,
) -> None:
    """HA 停机期间不计入连续断联；启动后必须重新等待完整阈值。

    Store 里的 last_success_at 只用于诊断。若把它当作计时锚点，HA 跨天重启后
    第一次短暂失败会立即写安全目标，这不是“持续超过 heartbeat_timeout”。
    """
    t0 = utc(2026, 1, 2, 12)
    old = t0 - timedelta(days=2)
    store = MemoryStore(
        {
            "version": 1,
            "updated_at": old.isoformat(),
            "last_success_at": old.isoformat(),
            "last_applied_command_id": None,
            "episode": None,
        }
    )
    service = FakeServiceCaller()
    watchdog, _notifier = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0)

    # 启动后第一轮失败：不能立即兜底。
    assert (
        await _evaluate(watchdog, t0 + timedelta(seconds=1), heartbeat_success=False)
        == STATE_DISCONNECTED
    )
    assert service.calls == []

    # 从本次启动起算超过阈值才触发。
    assert (
        await _evaluate(watchdog, t0 + timedelta(seconds=301), heartbeat_success=False)
        == STATE_SAFE_FALLBACK
    )
    assert service.calls == [33]


@pytest.mark.asyncio
async def test_initialize_can_resume_reload_epoch(base_config: dict) -> None:
    """An entry reload inside one HA process must not reset the outage timer."""
    t0 = utc(2026, 1, 2, 12)
    store = MemoryStore()
    service = FakeServiceCaller()
    watchdog, _notifier = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0 + timedelta(seconds=299), started_at=t0)
    assert watchdog.started_at == t0

    # The reload happens at t0+299; the same continuous outage has now lasted
    # 301 seconds, so the first failed poll must enter fallback immediately.
    assert (
        await _evaluate(watchdog, t0 + timedelta(seconds=301), heartbeat_success=False)
        == STATE_SAFE_FALLBACK
    )
    assert service.calls == [33]


@pytest.mark.asyncio
async def test_server_epoch_change_resets_ack_state(base_config: dict) -> None:
    t0 = utc(2026, 1, 2, 12)
    store = MemoryStore(
        {
            "version": 1,
            "last_applied_command_id": 42,
            "server_instance_id": "server-a",
            "episode": None,
        }
    )
    service = FakeServiceCaller()
    watchdog, _notifier = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0)
    assert watchdog.server_instance_id == "server-a"

    assert await watchdog.async_observe_server_instance("server-a", t0) is False
    assert watchdog.last_applied_command_id == 42

    assert await watchdog.async_observe_server_instance("server-b", t0) is True
    assert watchdog.server_instance_id == "server-b"
    assert watchdog.last_applied_command_id is None
    assert store.data is not None
    assert store.data["server_instance_id"] == "server-b"
    assert store.data["last_applied_command_id"] is None


@pytest.mark.asyncio
async def test_observe_mode_never_enters_fallback_or_writes(base_config: dict) -> None:
    t0 = utc(2026, 1, 2, 12)
    store = MemoryStore()
    service = FakeServiceCaller()
    watchdog, notifier = _make_watchdog(base_config, store, service)
    await watchdog.async_initialize(t0)

    state = await _evaluate(
        watchdog,
        t0 + timedelta(seconds=301),
        heartbeat_success=False,
        error=ErrorKind.TIMEOUT,
        allow_writes=False,
    )
    assert state == STATE_DISCONNECTED
    assert service.calls == []
    assert watchdog.episode is None
    assert notifier.created == []

    state = await _evaluate(
        watchdog,
        t0 + timedelta(seconds=302),
        core=_invalid_core(t0 + timedelta(seconds=302), "t_sup_hp", age_sec=301),
        allow_writes=False,
    )
    assert state == STATE_SENSOR_FAULT
    assert service.calls == []
    assert watchdog.episode is None
    assert notifier.created == []
