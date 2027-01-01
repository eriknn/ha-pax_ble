"""Stop, settings and polling, with the whole integration running."""

import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr

from .conftest import DOMAIN

STOP = "switch.fan_stop"
BOOST = "switch.fan_boostmode"
TRICKLE = "number.fan_fanspeed_trickle"
CYCLES = "select.fan_automatic_cycles"
OFF = {
    "BASIC_VENTILATION": b"\0\0",
    "SENSITIVITY": b"\0\0\0\0",
    "AUTOMATIC_CYCLES": b"\0",
}


async def switch(hass, entity_id, on):
    await hass.services.async_call(
        "switch", "turn_on" if on else "turn_off", {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done()


async def set_number(hass, entity_id, value):
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
    )
    await hass.async_block_till_done()


async def read_config(hass, coordinator):
    """The daily settings read."""
    coordinator._last_config_timestamp = None
    await coordinator.async_refresh()
    await hass.async_block_till_done()


async def test_stop_and_resume(hass, fan, entry):
    before = fan.stop_settings
    await switch(hass, STOP, True)
    assert fan.stop_settings == OFF
    assert hass.states.get(STOP).state == "on"

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.data[DOMAIN][entry.entry_id]["initial_refresh_task"]
    await hass.async_block_till_done()
    assert hass.states.get(STOP).state == "on"

    await switch(hass, STOP, False)
    assert fan.stop_settings == before
    assert hass.states.get(STOP).state == "off"


@pytest.mark.parametrize("failing", OFF)
@pytest.mark.parametrize("on", [True, False])
async def test_failed_stop_raises_and_can_be_repeated(
    hass, fan, entry, coordinator, failing, on
):
    before = fan.stop_settings
    if not on:
        await switch(hass, STOP, True)
    fan.fail_write = failing
    with pytest.raises(HomeAssistantError, match="Could not turn Stop"):
        await switch(hass, STOP, on)
    fan.fail_write = None
    await read_config(hass, coordinator)
    await switch(hass, STOP, True)
    assert fan.stop_settings == OFF
    await switch(hass, STOP, False)
    assert fan.stop_settings == before


async def test_stop_unreachable_fan_raises(hass, fan, entry):
    fan.reachable = False
    with pytest.raises(HomeAssistantError, match="cannot connect"):
        await switch(hass, STOP, True)
    assert hass.states.get(STOP).state == "off"


async def test_last_stop_command_wins(hass, fan, entry):
    before = fan.stop_settings
    fan.io_delay = 0.002
    first = hass.async_create_task(switch(hass, STOP, True))
    await asyncio.sleep(0.01)
    await switch(hass, STOP, False)
    await first
    assert fan.stop_settings == before
    assert hass.states.get(STOP).state == "off"


async def test_stop_off_when_off_sends_nothing(hass, fan, entry):
    clients = len(fan.clients)
    await switch(hass, STOP, False)
    assert len(fan.clients) == clients


async def test_failed_change_during_config_read_keeps_saved_settings(
    hass, fan, entry, coordinator
):
    before = fan.stop_settings
    await switch(hass, STOP, True)
    tasks = []

    async def change(name):
        if name == "MODE" and not tasks:
            tasks.append(
                hass.async_create_task(
                    hass.services.async_call(
                        "select",
                        "select_option",
                        {"entity_id": CYCLES, "option": "30 min"},
                        blocking=True,
                    )
                )
            )
        await asyncio.sleep(0)

    fan.on_read = change
    fan.fail_write = "AUTOMATIC_CYCLES"
    await read_config(hass, coordinator)
    await asyncio.gather(*tasks)
    fan.on_read = fan.fail_write = None

    assert hass.states.get(STOP).state == "on"
    await switch(hass, STOP, False)
    assert fan.stop_settings == before


@pytest.mark.parametrize("speed", [1500, 1510])
async def test_stop_during_boost(hass, fan, entry, speed):
    """The boost speed in Home Assistant must not matter for ending a boost."""
    await set_number(hass, "number.fan_boostmode_speed", speed)
    await switch(hass, BOOST, True)
    assert fan.values["BOOST"] == struct.pack("<BHH", 1, speed, 600)
    await switch(hass, STOP, True)
    assert fan.values["BOOST"] == struct.pack("<BHH", 0, 0, 0)
    assert fan.stop_settings == OFF


@pytest.mark.parametrize("refuses", [False, True])
@pytest.mark.parametrize("pin", ["1"])
async def test_wrong_pin_is_not_reported_as_done(hass, fan, entry, caplog, refuses):
    fan.refuses = refuses
    before = dict(fan.values)
    with pytest.raises(HomeAssistantError, match="check the PIN"):
        await switch(hass, STOP, True)
    assert hass.states.get(STOP).state == "off"
    await set_number(hass, TRICKLE, 1200)
    assert hass.states.get(TRICKLE).state == "1000"
    assert "Could not change" in caplog.text
    await switch(hass, BOOST, True)
    assert hass.states.get(BOOST).state == "off"
    assert fan.values == before


# No fast poll follows a failed change, so nothing else would close the
# connection before the next poll.
@pytest.mark.parametrize("model", ["Svensa"])
@pytest.mark.parametrize("refuses", [False, True])
@pytest.mark.parametrize("pin", ["1"])
async def test_svensa_wrong_pin_closes_the_connection(hass, fan, entry, caplog, refuses):
    fan.refuses = refuses
    await set_number(hass, TRICKLE, 1200)
    assert hass.states.get(TRICKLE).state == "1000"
    assert "Could not change" in caplog.text
    assert not fan.open_links


@pytest.mark.parametrize("model", ["Svensa"])
async def test_svensa_invalid_speed_closes_the_connection(hass, fan, entry):
    await set_number(hass, TRICKLE, 1210)
    assert not fan.writes
    assert not fan.open_links


@pytest.mark.parametrize("model", ["Svensa"])
async def test_svensa_cancelled_change_closes_the_connection(
    hass, fan, entry, coordinator
):
    """An automation in restart mode cancels the change that is running."""
    started = asyncio.Event()

    async def hang(name):
        started.set()
        await asyncio.Event().wait()

    fan.on_read = hang
    change = asyncio.create_task(coordinator.write_data("fanspeed_trickle"))
    await started.wait()
    assert fan.open_links
    change.cancel()
    with pytest.raises(asyncio.CancelledError):
        await change
    assert not fan.open_links


async def test_correct_pin_that_the_fan_does_not_confirm(hass, fan, entry, coordinator):
    """Some fans say that a correct PIN is wrong. They must stay usable."""

    async def not_confirmed():
        return False

    with patch.object(coordinator.fan, "checkAuth", not_confirmed):
        await set_number(hass, TRICKLE, 1200)
        assert hass.states.get(TRICKLE).state == "1200"
        await switch(hass, BOOST, True)
        assert hass.states.get(BOOST).state == "on"
        await switch(hass, STOP, True)
        assert fan.stop_settings == OFF


@pytest.mark.parametrize("model", ["Calima", "Svensa"])
@pytest.mark.parametrize("delay", range(0, 30, 3))
async def test_change_during_a_poll_is_sent(hass, fan, entry, coordinator, delay):
    fan.io_delay = 0.002
    coordinator._fast_poll_enabled = True
    poll = hass.async_create_task(coordinator.async_refresh())
    await asyncio.sleep(delay / 1000)
    await switch(hass, BOOST, True)
    await poll
    assert [data for name, data in fan.writes if name == "BOOST"] == [
        struct.pack("<BHH", 1, 2400, 600)
    ]


async def test_request_update_updates_the_entities(hass, fan, entry):
    fan.values["SENSOR_DATA"] = struct.pack("<4HBHB", 100, 90, 1, 1234, 0, 0, 0)
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    await hass.services.async_call(
        DOMAIN, "request_update", {"device_id": device.id}, blocking=True
    )
    assert hass.states.get("sensor.fan_rpm").state == "1234"


async def test_slow_poll_counts_once(hass, fan, entry, coordinator):
    """Each step of a poll has its own time limit; together they are one poll."""
    coordinator._deviceInfoLoaded = False
    coordinator._last_config_timestamp = None

    async def hang(*args, **kwargs):
        await asyncio.Event().wait()

    module = "custom_components.pax_ble.coordinator.asyncio"
    short = SimpleNamespace(**vars(asyncio))
    short.timeout = lambda seconds: asyncio.timeout(0.01)
    with patch(module, short), patch.object(coordinator.fan, "connect", hang):
        await coordinator.async_refresh()
    assert coordinator._connection_failures == 1
    await coordinator.async_refresh()
    assert coordinator._connection_failures == 0
