"""Adding a fan: the PIN, and closing the connection afterwards."""

import logging

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from .conftest import DOMAIN, MAC, PIN

NEW = "AA:BB:CC:00:00:02"


@pytest.fixture
async def add_fan(hass, entry):
    """Fill in the add device form of the options menu."""
    flow = hass.config_entries.options

    async def submit(pin, model="Calima"):
        result = await flow.async_init(entry.entry_id)
        result = await flow.async_configure(
            result["flow_id"], {"action": "add_device"}
        )
        return await flow.async_configure(
            result["flow_id"],
            {
                "name": "New",
                "model": model,
                "mac": NEW,
                "pin": pin,
                "scan_interval": 300,
                "scan_interval_fast": 5,
            },
        )

    return submit


async def test_correct_pin(hass, fan, entry, add_fan, caplog):
    caplog.set_level(logging.DEBUG)
    result = await add_fan(PIN)
    await hass.async_block_till_done()
    assert result["reason"] == "add_success"
    assert list(entry.data["devices"]) == [MAC, NEW.lower()]
    assert not [
        record
        for record in caplog.records
        if "pax_ble" in record.name and PIN in record.getMessage()
    ]


@pytest.mark.parametrize("new_pin", ["abc", "-1", "1.5", "99999999999"])
async def test_impossible_pin(fan, entry, add_fan, new_pin):
    result = await add_fan(new_pin)
    assert result["errors"] == {"pin": "invalid_pin"}
    assert list(entry.data["devices"]) == [MAC]
    assert not fan.open_links


async def test_no_pin_can_be_accepted(hass, fan, entry, add_fan):
    result = await add_fan("")
    assert result["step_id"] == "wrong_pin"
    assert not fan.open_links
    await hass.config_entries.options.async_configure(
        result["flow_id"], {"wrong_pin_selector": "accept"}
    )
    await hass.async_block_till_done()
    assert entry.data["devices"][NEW.lower()]["pin"] == "0"


async def test_failed_pairing_closes_the_connection(hass, fan, entry, add_fan):
    result = await add_fan("1")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"wrong_pin_selector": "pair"}
    )
    assert result["errors"] == {"base": "cannot_pair"}
    assert not fan.open_links


@pytest.mark.parametrize("new_pin", ["abc", "77"])
async def test_edit_pin(hass, entry, new_pin):
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"action": "edit_device"})
    result = await flow.async_configure(result["flow_id"], {"selected_device": MAC})
    result = await flow.async_configure(
        result["flow_id"], {"pin": new_pin, "scan_interval": 300, "scan_interval_fast": 5}
    )
    await hass.async_block_till_done()
    if new_pin == "abc":
        assert result["errors"] == {"pin": "invalid_pin"}
        assert entry.data["devices"][MAC]["pin"] == PIN
    else:
        assert result["reason"] == "edit_success"
        assert entry.data["devices"][MAC]["pin"] == new_pin


async def test_remove_device(hass, fan, entry, add_fan, caplog):
    """Only the selected fan is removed, without deprecated device lookups."""
    await add_fan(PIN)
    await hass.async_block_till_done()
    devices = dr.async_get(hass)
    entities = er.async_get(hass)

    def registered():
        return {
            mac: len(er.async_entries_for_device(entities, device.id))
            for device in dr.async_entries_for_config_entry(devices, entry.entry_id)
            for domain, mac in device.identifiers
            if domain == DOMAIN
        }

    before = registered()
    assert set(before) == {MAC, NEW.lower()} and all(before.values())

    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(result["flow_id"], {"action": "remove_device"})
    result = await flow.async_configure(
        result["flow_id"], {"selected_device": NEW.lower()}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "remove_success"
    assert registered() == {MAC: before[MAC]}
    assert list(entry.data["devices"]) == [MAC]
    assert "async_get_device" not in caplog.text
