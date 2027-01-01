"""Simulated fans for tests that run the integration inside Home Assistant.

The fakes replace the Bluetooth connection only: entities, coordinators and
device classes are the real ones.
"""

import asyncio
import datetime as dt
import struct
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from bleak.exc import BleakError

try:
    from pytest_homeassistant.common import MockConfigEntry
except ImportError:
    # Home Assistant before 2026.11 has no test package of its own. Remove this
    # when the oldest version in hacs.json is newer than that.
    from pytest_homeassistant_custom_component.common import MockConfigEntry

sys.path.insert(0, str(Path(__file__).parents[1]))

from custom_components.pax_ble.devices import base_device  # noqa: E402
from custom_components.pax_ble.devices.calima import Calima  # noqa: E402
from custom_components.pax_ble.devices.svensa import Svensa  # noqa: E402

DOMAIN = "pax_ble"
MAC = "aa:bb:cc:00:00:01"
PIN = "1234"


def _uuids(model):
    return {
        key.removeprefix("CHARACTERISTIC_"): uuid
        for key, uuid in model(None, MAC, 0).chars.items()
    }


CALIMA = _uuids(Calima)
SVENSA = _uuids(Svensa)


class FakeFan:
    """Remembers what is written. Takes one connection, like the real fan."""

    def __init__(self, model="Calima"):
        self.uuids = SVENSA if model == "Svensa" else CALIMA
        self.pin_sent = None
        self.refuses = False  # what a write without the right PIN does
        self.reachable = True
        self.clients = []
        self.writes = []
        self.io_delay = 0
        self.fail_write = None  # name of a setting: the link drops on writing it
        self.on_read = None  # async callback, called with the name of a setting
        if model == "Svensa":
            self.values = {
                "SENSOR_DATA": struct.pack("<2B4H5B", 0, 0, 100, 1, 1, 0, 0, 0, 0, 20, 0),
                "BOOST": struct.pack("<BHH", 0, 0, 0),
                "MODE": b"\0",
                "AUTOMATIC_CYCLES": struct.pack("<3BH", 0, 0, 0, 1000),
                "CONSTANT_OPERATION": struct.pack("<BH", 1, 1000),
                "HUMIDITY": struct.pack("<BBH", 1, 1, 1000),
                "PRESENCE_GAS": b"\1\1\1\1",
                "PAUSE": b"\0\5",
                "TIME_FUNCTIONS": struct.pack("<3BH", 5, 0, 0, 1000),
            }
        else:
            self.values = {
                "SENSOR_DATA": struct.pack("<4HBHB", 100, 90, 1, 1000, 0, 0, 0),
                "BOOST": struct.pack("<BHH", 0, 0, 0),
                "MODE": b"\0",
                "AUTOMATIC_CYCLES": b"\1",
                "LEVEL_OF_FAN_SPEED": struct.pack("<HHH", 2250, 1625, 1000),
                "TEMP_HEAT_DISTRIBUTOR": struct.pack("<BHH", 20, 1000, 1000),
                "TIME_FUNCTIONS": b"\0\5",
                "SENSITIVITY": b"\1\2\1\3",
                "NIGHT_MODE": bytes([0, 1, 1, 2, 2]),
                "BASIC_VENTILATION": b"\1\1",
            }

    def name(self, uuid):
        return next(key for key, value in self.uuids.items() if value == uuid)

    @property
    def open_links(self):
        return [client for client in self.clients if client.is_connected]

    @property
    def stop_settings(self):
        """The settings that can start the fan."""
        keys = ("BASIC_VENTILATION", "SENSITIVITY", "AUTOMATIC_CYCLES")
        return {key: self.values[key] for key in keys}


class FakeClient:
    def __init__(self, fan, callback):
        self.fan = fan
        self.callback = callback
        self.is_connected = True
        self.services = SimpleNamespace(get_characteristic=lambda uuid: object())

    def _drop(self):
        if self.is_connected:
            self.is_connected = False
            self.callback(self)

    async def _io(self):
        await asyncio.sleep(self.fan.io_delay)
        if not self.is_connected:
            raise BleakError("not connected")

    async def read_gatt_char(self, uuid):
        await self._io()
        name = self.fan.name(uuid)
        if self.fan.on_read:
            await self.fan.on_read(name)
        if name == "CLOCK":
            now = dt.datetime.now()
            return bytes([now.isoweekday(), now.hour, now.minute, now.second])
        if name == "PIN_CONFIRMATION":
            return bytes([self.fan.pin_sent == int(PIN)])
        return self.fan.values.get(name, b"text")

    async def write_gatt_char(self, uuid, data, response=True):
        await self._io()
        name = self.fan.name(uuid)
        if name == self.fan.fail_write:
            self._drop()
            raise BleakError("link dropped")
        if name == "PIN_CODE":
            self.fan.pin_sent = struct.unpack("<I", data)[0]
        elif name != "CLOCK":
            self.fan.writes.append((name, bytes(data)))
            # Without the right PIN one real Svara refuses a write, another
            # acknowledges it and ignores it.
            if self.fan.pin_sent == int(PIN):
                self.fan.values[name] = bytes(data)
            elif self.fan.refuses:
                raise BleakError("[org.bluez.Error.NotPermitted] Write not permitted")

    async def disconnect(self):
        await asyncio.sleep(0)
        self._drop()


@pytest.fixture
def model():
    return "Calima"


@pytest.fixture
def fan(model):
    return FakeFan(model)


@pytest.fixture(autouse=True)
def bluetooth(enable_custom_integrations, fan):
    async def establish_connection(cls, device, disconnected_callback, **kwargs):
        await asyncio.sleep(0)
        if not fan.reachable:
            raise BleakError("unreachable")
        assert not fan.open_links, "the fan takes one connection"
        fan.pin_sent = None
        client = FakeClient(fan, disconnected_callback)
        fan.clients.append(client)
        return client

    with (
        patch.object(base_device, "establish_connection", establish_connection),
        patch.object(
            base_device.bluetooth,
            "async_ble_device_from_address",
            lambda hass, mac: mac,
        ),
        patch("homeassistant.setup.async_process_deps_reqs"),
        patch(
            "homeassistant.requirements.RequirementsManager.async_process_requirements"
        ),
    ):
        yield


@pytest.fixture
def pin():
    return PIN


@pytest.fixture
async def entry(hass, model, pin):
    """The integration, loaded, with one fan."""
    hass.config.components.update({"bluetooth", "bluetooth_adapters"})
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="Pax BLE",
        unique_id="Pax BLE",
        version=2,
        data={
            "devices": {
                MAC: {
                    "name": "Fan",
                    "model": model,
                    "mac": MAC,
                    "pin": pin,
                    "scan_interval": 300,
                    "scan_interval_fast": 5,
                }
            }
        },
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.data[DOMAIN][config_entry.entry_id]["initial_refresh_task"]
    await hass.async_block_till_done()
    return config_entry


@pytest.fixture
def coordinator(hass, entry):
    return hass.data[DOMAIN][entry.entry_id]["devices"][MAC]
