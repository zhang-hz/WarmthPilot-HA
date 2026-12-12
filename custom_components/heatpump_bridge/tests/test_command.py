"""命令执行器纯单元测试：过期、整数、限幅、幂等、失败与白名单。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import FakeServiceCaller, utc

from custom_components.heatpump_bridge.command import CommandExecutor
from custom_components.heatpump_bridge.protocol import CommandData


def _command(
    *,
    command_id: int = 42,
    command_type: str = "control",
    target: int = 31,
    now=None,
    issued_delta: int = -5,
    expires_delta: int = 120,
) -> CommandData:
    now = now or utc(2026, 1, 2, 12)
    return CommandData(
        id=command_id,
        type=command_type,
        target_temp_c=target,
        issued_at=now + timedelta(seconds=issued_delta),
        expires_at=now + timedelta(seconds=expires_delta),
        reason_code="active_adjust",
    )


@pytest.mark.asyncio
async def test_command_success_updates_ack(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    result = await executor.async_execute(_command(now=now), now)
    assert result.outcome == "applied"
    assert result.applied is True
    assert result.command_id == 42
    assert service.calls == [31]
    assert executor.last_applied_command_id == 42


@pytest.mark.asyncio
async def test_duplicate_command_id_is_idempotent(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    executor = CommandExecutor(
        base_config, last_applied_command_id=42, service_caller=service
    )
    result = await executor.async_execute(_command(now=now), now)
    assert result.outcome == "duplicate"
    assert service.calls == []
    assert executor.last_applied_command_id == 42

    # 已经执行过的 ID 在下一轮再次出现也不再调用服务。
    executor2 = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    first = await executor2.async_execute(_command(command_id=7, now=now), now)
    second = await executor2.async_execute(_command(command_id=7, now=now), now)
    assert first.outcome == "applied"
    assert second.outcome == "duplicate"
    assert service.calls == [31]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "expected_outcome"),
    [(24, "rejected"), (39, "rejected"), (31.5, "rejected")],
)
async def test_out_of_range_and_non_integer_targets_rejected(
    base_config: dict, target, expected_outcome: str
) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    result = await executor.async_execute(_command(target=target, now=now), now)
    assert result.outcome == expected_outcome
    assert service.calls == []
    assert executor.last_applied_command_id is None


@pytest.mark.asyncio
async def test_unknown_command_type_rejected(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    result = await executor.async_execute(
        _command(command_type="set_mode", now=now), now
    )
    assert result.outcome == "rejected"
    assert result.applied is False
    assert service.calls == []
    assert executor.last_applied_command_id is None


@pytest.mark.asyncio
async def test_expired_command_discarded(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    result = await executor.async_execute(
        _command(now=now, issued_delta=-200, expires_delta=-1), now
    )
    assert result.outcome == "expired"
    assert service.calls == []


@pytest.mark.asyncio
async def test_command_older_than_max_age_discarded(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    result = await executor.async_execute(
        _command(
            now=now,
            issued_delta=-(base_config["max_command_age_sec"] + 1),
            expires_delta=120,
        ),
        now,
    )
    assert result.outcome == "expired"
    assert service.calls == []


@pytest.mark.asyncio
async def test_service_failure_does_not_ack_or_retry(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    service.fail = True
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    command = _command(now=now)
    first = await executor.async_execute(command, now)
    second = await executor.async_execute(command, now)
    assert first.outcome == "failed"
    assert first.applied is False
    assert executor.last_applied_command_id is None
    assert second.outcome == "failed"
    assert service.calls == [31]  # 同一失败 ID 不进入高频重试


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("command_type", "target"),
    [("control", 31), ("echo_probe", 30), ("echo_restore", 32)],
)
async def test_documented_command_types_execute_same_whitelist(
    base_config: dict, command_type: str, target: int
) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    result = await executor.async_execute(
        _command(command_type=command_type, target=target, now=now), now
    )
    assert result.outcome == "applied"
    assert result.applied is True
    assert service.calls == [target]
    assert executor.last_applied_command_id == 42


@pytest.mark.asyncio
@pytest.mark.parametrize("command_type", ["echo_probe", "echo_restore"])
async def test_probe_restore_duplicate_id_is_idempotent(
    base_config: dict, command_type: str
) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    first = await executor.async_execute(
        _command(command_id=77, command_type=command_type, now=now), now
    )
    second = await executor.async_execute(
        _command(command_id=77, command_type=command_type, now=now), now
    )
    assert first.outcome == "applied"
    assert second.outcome == "duplicate"
    assert service.calls == [31]
    assert executor.last_applied_command_id == 77

    # 比已 ACK ID 更旧的 probe/restore 同样幂等跳过。
    older = CommandExecutor(
        base_config, last_applied_command_id=77, service_caller=service
    )
    older_result = await older.async_execute(
        _command(command_id=76, command_type=command_type, now=now), now
    )
    assert older_result.outcome == "duplicate"
    assert service.calls == [31]
    assert older.last_applied_command_id == 77


@pytest.mark.asyncio
@pytest.mark.parametrize("command_type", ["echo_probe", "echo_restore"])
@pytest.mark.parametrize(
    ("target", "outcome"),
    [(24, "rejected"), (39, "rejected"), (31.5, "rejected")],
)
async def test_probe_restore_target_validation(
    base_config: dict, command_type: str, target, outcome: str
) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    result = await executor.async_execute(
        _command(command_type=command_type, target=target, now=now), now
    )
    assert result.outcome == outcome
    assert service.calls == []
    assert executor.last_applied_command_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("command_type", ["echo_probe", "echo_restore"])
async def test_probe_restore_expired_and_too_old_rejected(
    base_config: dict, command_type: str
) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    expired = await executor.async_execute(
        _command(
            command_type=command_type,
            now=now,
            issued_delta=-200,
            expires_delta=-1,
        ),
        now,
    )
    too_old = await executor.async_execute(
        _command(
            command_type=command_type,
            command_id=43,
            now=now,
            issued_delta=-(base_config["max_command_age_sec"] + 1),
            expires_delta=120,
        ),
        now,
    )
    assert expired.outcome == "expired"
    assert too_old.outcome == "expired"
    assert service.calls == []
    assert executor.last_applied_command_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("command_type", ["echo_probe", "echo_restore"])
async def test_probe_restore_service_failure_does_not_ack(
    base_config: dict, command_type: str
) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    service.fail = True
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    first = await executor.async_execute(
        _command(command_id=88, command_type=command_type, now=now), now
    )
    second = await executor.async_execute(
        _command(command_id=88, command_type=command_type, now=now), now
    )
    assert first.outcome == "failed"
    assert second.outcome == "failed"
    assert service.calls == [31]
    assert executor.last_applied_command_id is None


@pytest.mark.asyncio
async def test_no_command_and_suppression(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    assert (await executor.async_execute(None, now)).outcome == "none"
    suppressed = executor.suppress(_command(now=now))
    assert suppressed.outcome == "suppressed"
    assert service.calls == []
    assert executor.last_applied_command_id is None


@pytest.mark.asyncio
async def test_command_at_exact_expiry_is_rejected(base_config: dict) -> None:
    now = utc(2026, 1, 2, 12)
    service = FakeServiceCaller()
    executor = CommandExecutor(
        base_config, last_applied_command_id=None, service_caller=service
    )
    result = await executor.async_execute(
        _command(now=now, issued_delta=-120, expires_delta=0), now
    )
    assert result.outcome == "expired"
    assert service.calls == []
