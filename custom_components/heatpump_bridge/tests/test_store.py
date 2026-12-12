"""HA Store adapter: write failures and corrupt files must be visible."""

from __future__ import annotations

from pathlib import Path

import pytest
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError

from custom_components.heatpump_bridge.const import STORE_KEY_TEMPLATE
from custom_components.heatpump_bridge.store import BridgeStore, BridgeStoreError


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_write_error_is_not_swallowed(hass) -> None:
    """HA's base Store logs WriteError and returns success; the watchdog needs
    a real exception to keep the episode dirty and retry."""
    store = BridgeStore(hass, "strict_write")

    async def fail_write(*args, **kwargs):
        raise WriteError("No space left on device")

    # pytest-homeassistant-custom-component has its own autospec patch on the
    # base method; temporarily restore it by hand before fixture teardown.
    original = Store._async_write_data
    Store._async_write_data = fail_write
    try:
        with pytest.raises(BridgeStoreError):
            await store.async_save({"version": 1, "episode": {"active": True}})
    finally:
        Store._async_write_data = original


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_corrupt_store_file_is_reported(hass) -> None:
    key = STORE_KEY_TEMPLATE.format(entry_id="corrupt_entry")
    path = Path(hass.config.path(".storage", key))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not-json", encoding="utf-8")

    store = BridgeStore(hass, "corrupt_entry")
    with pytest.raises(BridgeStoreError):
        await store.async_load()


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_absent_store_returns_none(hass) -> None:
    store = BridgeStore(hass, "absent_entry")
    assert await store.async_load() is None
