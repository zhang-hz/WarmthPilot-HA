"""HA config flow harness 测试：成功、Token 错误、URL/Token 拒绝、网络失败。"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from conftest import utc
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.heatpump_bridge.config_flow import (
    CURVE_FORM_PREFIX,
)
from custom_components.heatpump_bridge.const import (
    CONNECTION_KEYS,
    DOMAIN,
    SAFETY_KEYS,
)
from custom_components.heatpump_bridge.errors import (
    BridgeAuthError,
    BridgeConnectionError,
    BridgeProtocolError,
    BridgeServerError,
)


def _connection_input(config: dict) -> dict:
    return {
        key: config[key] for key in CONNECTION_KEYS if config.get(key) not in (None, "")
    }


def _safety_input(config: dict) -> dict:
    data = {
        key: config[key]
        for key in SAFETY_KEYS
        if key != "safe_curve" and config.get(key) is not None
    }
    data["notify_service"] = config.get("notify_service") or ""
    for index, point in enumerate(config["safe_curve"], start=1):
        data[f"{CURVE_FORM_PREFIX}{index}_outdoor_c"] = point["outdoor_c"]
        data[f"{CURVE_FORM_PREFIX}{index}_supply_c"] = point["supply_c"]
    return data


async def _set_states(hass) -> None:
    now = utc(2026, 1, 2, 12)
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


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_success(hass, base_config: dict) -> None:
    hass.config.language = "zh-Hans"
    await _set_states(hass)
    with (
        patch(
            "custom_components.heatpump_bridge.config_flow.async_ping_bridge",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.heatpump_bridge.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        assert flow["type"] is FlowResultType.FORM
        assert flow["step_id"] == "user"

        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], user_input=_connection_input(base_config)
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "safety"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            user_input={**_safety_input(base_config), "force_observe": True},
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == "WarmthPilot 热泵桥接"
        assert result["data"]["server_url"] == "http://100.64.0.10:8090"
        assert result["data"]["safe_curve"][0] == {"outdoor_c": 15, "supply_c": 27}
        assert result["data"]["bridge_token"] == base_config["bridge_token"]
        assert result["data"]["force_observe"] is True
        assert result["data"]["availability_freshness"] is False
        assert result["result"].unique_id == DOMAIN


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_auth_error_blocks_entry(hass, base_config: dict) -> None:
    await _set_states(hass)
    with patch(
        "custom_components.heatpump_bridge.config_flow.async_ping_bridge",
        new=AsyncMock(side_effect=BridgeAuthError(401)),
    ):
        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], user_input=_connection_input(base_config)
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "invalid_auth"}
    assert hass.config_entries.async_entries(DOMAIN) == []


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_protocol_error_blocks_entry(hass, base_config: dict) -> None:
    await _set_states(hass)
    with patch(
        "custom_components.heatpump_bridge.config_flow.async_ping_bridge",
        new=AsyncMock(side_effect=BridgeProtocolError("bad", "api_version")),
    ):
        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], user_input=_connection_input(base_config)
        )
    assert result["errors"] == {"base": "invalid_response"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_server_error_blocks_entry(hass, base_config: dict) -> None:
    await _set_states(hass)
    with patch(
        "custom_components.heatpump_bridge.config_flow.async_ping_bridge",
        new=AsyncMock(side_effect=BridgeServerError(503)),
    ):
        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], user_input=_connection_input(base_config)
        )
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_public_http_rejected(hass, base_config: dict) -> None:
    await _set_states(hass)
    data = _connection_input(base_config)
    data["server_url"] = "http://203.0.113.10:8090"
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], user_input=data
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"server_url": "http_public_not_allowed"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_short_token_rejected(hass, base_config: dict) -> None:
    await _set_states(hass)
    data = _connection_input(base_config)
    data["bridge_token"] = "short"
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], user_input=data
    )
    assert result["errors"] == {"bridge_token": "token_too_short"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_network_failure_allows_offline_install(
    hass, base_config: dict
) -> None:
    hass.config.language = "zh-Hans"
    await _set_states(hass)
    with (
        patch(
            "custom_components.heatpump_bridge.config_flow.async_ping_bridge",
            new=AsyncMock(side_effect=BridgeConnectionError()),
        ),
        patch(
            "custom_components.heatpump_bridge.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], user_input=_connection_input(base_config)
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "safety"
        assert "网络失败" in result["description_placeholders"]["network_warning"]
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input=_safety_input(base_config)
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_missing_entity_rejected(hass, base_config: dict) -> None:
    await _set_states(hass)
    hass.states.async_remove("sensor.floor_return")
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], user_input=_connection_input(base_config)
    )
    assert result["errors"] == {"floor_return_temp_entity": "entity_not_found"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_missing_floor_supply_entity_rejected(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    hass.states.async_remove("sensor.floor_supply")
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], user_input=_connection_input(base_config)
    )
    assert result["errors"] == {"floor_supply_temp_entity": "entity_not_found"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_options_flow_saves_safety_subset(hass, base_config: dict) -> None:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="WarmthPilot 热泵桥接",
        data=base_config,
        options={},
        entry_id="options_entry",
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    changed = _safety_input(
        {
            **base_config,
            "poll_interval_sec": 30,
            "min_target_c": 26,
            "max_target_c": 39,
            "availability_freshness": True,
        }
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input=changed
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["poll_interval_sec"] == 30
    assert result["data"]["min_target_c"] == 26
    assert result["data"]["availability_freshness"] is True
    assert result["data"]["notify_service"] == "notify.test_phone"
    # 选项只包含安全字段，不包含 Token/实体/URL。
    assert "bridge_token" not in result["data"]
    assert "server_url" not in result["data"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_optional_entities_can_be_empty(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    data = _connection_input(base_config)
    data["secondary_indoor_temp_entity"] = ""
    data["outdoor_fallback_entity"] = ""
    with (
        patch(
            "custom_components.heatpump_bridge.config_flow.async_ping_bridge",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "custom_components.heatpump_bridge.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        flow = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], user_input=data
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "safety"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], user_input=_safety_input(base_config)
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["secondary_indoor_temp_entity"] is None
    assert result["data"]["outdoor_fallback_entity"] is None


def _form_default(result, key: str):
    for marker in result["data_schema"].schema:
        if str(marker) == key:
            default = getattr(marker, "default", None)
            return default() if callable(default) else default
    raise AssertionError(f"missing field {key}")


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_error_keeps_previous_input(hass, base_config: dict) -> None:
    """A typo must not force the user to re-enter every field from scratch."""
    await _set_states(hass)
    data = _connection_input(base_config)
    data["server_url"] = "http://203.0.113.10:8090"
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], user_input=data
    )
    assert result["errors"] == {"server_url": "http_public_not_allowed"}
    assert _form_default(result, "server_url") == "http://203.0.113.10:8090"
    assert _form_default(result, "bridge_token") == base_config["bridge_token"]
    assert _form_default(result, "climate_entity") == "climate.living_heatpump"


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_rejects_climate_without_single_target_support(
    hass, base_config: dict
) -> None:
    """The only allowed write is set_temperature; range-only entities cannot work."""
    await _set_states(hass)
    now = utc(2026, 1, 2, 12)
    hass.states.async_set(
        "climate.living_heatpump",
        "heat",
        {"temperature": 32, "supported_features": 0},
        timestamp=now.timestamp(),
    )
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], user_input=_connection_input(base_config)
    )
    assert result["errors"] == {"climate_entity": "entity_not_supported"}


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reauth_updates_connection_without_replacing_entry(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="WarmthPilot 热泵桥接",
        data=base_config,
        options={},
        entry_id="reauth_entry",
    )
    entry.add_to_hass(hass)
    flow = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_REAUTH,
            "entry_id": entry.entry_id,
        },
    )
    assert flow["type"] is FlowResultType.FORM
    assert flow["step_id"] == "reauth"

    changed = _connection_input(base_config)
    changed["bridge_token"] = "new-token-0123456789abcdef0123456789abcdef"
    changed["server_url"] = "http://100.64.0.11:8090"
    with patch(
        "custom_components.heatpump_bridge.config_flow.async_ping_bridge",
        new=AsyncMock(return_value=None),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], user_input=changed
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.entry_id == "reauth_entry"
    assert entry.data["bridge_token"] == changed["bridge_token"]
    assert entry.data["server_url"] == "http://100.64.0.11:8090"
    # Safety fields are preserved from the existing entry.
    assert entry.data["safe_curve"] == base_config["safe_curve"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reconfigure_updates_entities_without_replacing_entry(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="WarmthPilot 热泵桥接",
        data=base_config,
        options={},
        entry_id="reconfigure_entry",
    )
    entry.add_to_hass(hass)
    flow = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    assert flow["type"] is FlowResultType.FORM
    assert flow["step_id"] == "reconfigure"

    changed = _connection_input(base_config)
    changed["secondary_indoor_temp_entity"] = ""
    with patch(
        "custom_components.heatpump_bridge.config_flow.async_ping_bridge",
        new=AsyncMock(return_value=None),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], user_input=changed
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.entry_id == "reconfigure_entry"
    assert entry.data["secondary_indoor_temp_entity"] is None
    assert entry.data["bridge_token"] == base_config["bridge_token"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_reauth_rejects_invalid_token_and_keeps_entry(
    hass, base_config: dict
) -> None:
    await _set_states(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="WarmthPilot 热泵桥接",
        data=base_config,
        options={},
        entry_id="reauth_bad",
    )
    entry.add_to_hass(hass)
    flow = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_REAUTH, "entry_id": entry.entry_id},
    )
    changed = _connection_input(base_config)
    changed["bridge_token"] = "wrong-token-0123456789abcdef0123456789"
    with patch(
        "custom_components.heatpump_bridge.config_flow.async_ping_bridge",
        new=AsyncMock(side_effect=BridgeAuthError(401)),
    ):
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], user_input=changed
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data["bridge_token"] == base_config["bridge_token"]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_config_flow_missing_target_frequency_rejected(
    hass, base_config: dict
) -> None:
    """Both compressor frequency entities are required and validated live."""
    await _set_states(hass)
    hass.states.async_remove("sensor.comp_target_freq")
    flow = await hass.config_entries.flow.async_init(
        "heatpump_bridge", context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], user_input=_connection_input(base_config)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {
        "compressor_target_frequency_entity": "entity_not_found"
    }
