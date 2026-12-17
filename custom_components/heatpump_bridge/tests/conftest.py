"""共享测试夹具：fake HA state、内存 Store、fake notifier/service caller。"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

pytest_plugins = ["pytest_homeassistant_custom_component"]


def pytest_configure(config) -> None:
    """HA harness uses async autouse fixtures; run pytest-asyncio in auto mode."""
    config.option.asyncio_mode = "auto"


from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import pytest

from custom_components.heatpump_bridge.models import SafeEpisode
from custom_components.heatpump_bridge.validation import validate_config


def utc(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


@dataclass
class FakeState:
    entity_id: str
    state: str
    attributes: dict[str, Any] = field(default_factory=dict)
    last_updated: datetime | None = None
    last_reported: datetime | None = None


class FakeStates:
    """Minimal ``hass.states`` replacement for pure snapshot tests."""

    def __init__(self, states: dict[str, FakeState] | None = None) -> None:
        self._states = dict(states or {})

    def get(self, entity_id: str) -> FakeState | None:
        return self._states.get(entity_id)

    def set(
        self,
        entity_id: str,
        state: str,
        *,
        last_updated: datetime,
        last_reported: datetime | None = None,
        **attributes: Any,
    ) -> FakeState:
        fake = FakeState(entity_id, state, attributes, last_updated, last_reported)
        self._states[entity_id] = fake
        return fake

    def remove(self, entity_id: str) -> None:
        self._states.pop(entity_id, None)


class MemoryStore:
    """In-memory EpisodeStore with failure injection."""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        self.data = data
        self.saved: list[dict[str, Any]] = []
        self.fail_load = False
        self.fail_save = False

    async def async_load(self) -> dict[str, Any] | None:
        if self.fail_load:
            raise OSError("load failed")
        return self.data

    async def async_save(self, data: dict[str, Any]) -> None:
        if self.fail_save:
            raise OSError("save failed")
        self.data = data
        self.saved.append(data)


class FakeNotifier:
    """Records notification calls without touching HA."""

    def __init__(
        self, notification_id: str = "notif_test", has_notify_service: bool = False
    ) -> None:
        self.notification_id = notification_id
        self.has_notify_service = has_notify_service
        self.created: list[SafeEpisode] = []
        self.restored: list[SafeEpisode] = []
        self.dismissed: list[SafeEpisode] = []
        self.notified: list[SafeEpisode] = []
        self.exit_notified: list[SafeEpisode] = []
        self.fail_create = False
        self.notify_error: str | None = None

    async def async_create_notification(self, episode: SafeEpisode) -> None:
        if self.fail_create:
            raise RuntimeError("notification failed")
        self.created.append(episode)

    async def async_restore_notification(self, episode: SafeEpisode) -> None:
        self.restored.append(episode)

    async def async_dismiss_notification(self, episode: SafeEpisode) -> None:
        self.dismissed.append(episode)

    async def async_send_notify(self, episode: SafeEpisode) -> str | None:
        self.notified.append(episode)
        return self.notify_error

    async def async_send_exit_notify(self, episode: SafeEpisode) -> str | None:
        self.exit_notified.append(episode)
        return self.notify_error


class FakeServiceCaller:
    """Records target temperatures; optional failure."""

    def __init__(self) -> None:
        self.calls: list[int] = []
        self.fail = False
        self.error_type: type[Exception] = RuntimeError

    async def __call__(self, target_c: int) -> None:
        self.calls.append(target_c)
        if self.fail:
            raise self.error_type("service down")


@pytest.fixture
def base_config() -> dict[str, Any]:
    """A valid config with fixed test entities and no secrets."""
    return validate_config(
        {
            "server_url": "http://100.64.0.10:8090",
            "bridge_token": "test-token-0123456789abcdef0123456789abcdef",
            "climate_entity": "climate.living_heatpump",
            "supply_temp_entity": "sensor.supply",
            "return_temp_entity": "sensor.return",
            "floor_supply_temp_entity": "sensor.floor_supply",
            "floor_return_temp_entity": "sensor.floor_return",
            "indoor_temp_entity": "sensor.indoor",
            "secondary_indoor_temp_entity": "sensor.indoor_bedroom",
            "compressor_frequency_entity": "sensor.comp_actual_freq",
            "compressor_target_frequency_entity": "sensor.comp_target_freq",
            "outdoor_fallback_entity": "sensor.outdoor_fallback",
            "notify_service": "notify.test_phone",
            "poll_interval_sec": 15,
            "heartbeat_timeout_sec": 300,
            "sensor_timeout_sec": 300,
            "min_target_c": 25,
            "max_target_c": 38,
            "safe_curve": [
                {"outdoor_c": 15, "supply_c": 27},
                {"outdoor_c": 5, "supply_c": 31},
                {"outdoor_c": -5, "supply_c": 35},
            ],
            "default_outdoor_c": 0,
            "weather_cache_max_age_sec": 1800,
            "max_command_age_sec": 900,
        }
    )
