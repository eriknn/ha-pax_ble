"""Unit tests for BaseDevice connection handling (no Home Assistant runtime required).

On BlueZ a bleak client keeps its D-Bus connection open until disconnect()
completes on it, so every client that connected must end up closed.
"""

import pathlib
import sys

# This directory's select.py and time.py would shadow the standard library
# modules that asyncio imports.
_HERE = pathlib.Path(__file__).resolve().parent
sys.path[:] = [p for p in sys.path if pathlib.Path(p).resolve() != _HERE]

import asyncio  # noqa: E402
import importlib  # noqa: E402
import types  # noqa: E402
import unittest  # noqa: E402


def _stub(name, **attrs):
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    sys.modules[name] = module
    return module


class BleakError(Exception):
    pass


_bluetooth = _stub(
    "homeassistant.components.bluetooth",
    async_ble_device_from_address=lambda hass, mac: object(),
)
_stub("homeassistant")
_stub("homeassistant.components", bluetooth=_bluetooth)
_stub("bleak")
_stub("bleak.exc", BleakError=BleakError)
_stub(
    "bleak_retry_connector",
    clear_cache=None,
    establish_connection=None,
    BleakClientWithServiceCache=None,
    close_stale_connections=None,
)
# Loaded as a package of its own, so pax_ble/__init__.py is not imported.
_devices = _stub("pax_ble_devices")
_devices.__path__ = [str(_HERE / "devices")]
base_device = importlib.import_module("pax_ble_devices.base_device")
calima = importlib.import_module("pax_ble_devices.calima")


class FakeClient:
    """Closed only once disconnect() has run to completion, like bleak on BlueZ."""

    def __init__(self, callback):
        self.callback = callback
        self.is_connected = True
        self.closed = False
        self.fail_next = False
        self.broken = None  # "raise" or "hang": disconnect() never works
        self.disconnects = 0

    def drop(self):
        if self.is_connected:
            self.is_connected = False
            self.callback(self)

    async def disconnect(self):
        self.disconnects += 1
        if self.closed:
            return
        if self.broken == "raise":
            raise BleakError("disconnect failed")
        if self.broken == "hang":
            await asyncio.Event().wait()
        if self.fail_next:
            self.fail_next = False
            raise BleakError("disconnect failed")
        if self.is_connected:
            await asyncio.sleep(0.02)
            self.drop()
            await asyncio.sleep(0.02)
        self.closed = True


class FakeHass:
    def __init__(self):
        self.tasks = set()

    def async_create_background_task(self, coro, name):
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task


class ConnectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clients = []
        self.drop_during_connect = False

        async def establish_connection(cls, device, disconnected_callback, **kwargs):
            await asyncio.sleep(0)
            client = FakeClient(disconnected_callback)
            self.clients.append(client)
            if self.drop_during_connect:
                self.drop_during_connect = False
                client.drop()
            return client

        base_device.establish_connection = establish_connection
        self.device = base_device.BaseDevice(FakeHass(), "58:2b:db:00:00:00", 0)

    def assert_closed(self, *clients):
        self.assertEqual([c.closed for c in clients], [True] * len(clients))

    async def test_normal_disconnect_closes_once(self):
        await self.device.connect()
        await self.device.disconnect()
        self.assert_closed(*self.clients)
        self.assertEqual(self.clients[0].disconnects, 1)

    async def test_dropped_client_is_closed(self):
        await self.device.connect()
        self.clients[0].drop()
        await asyncio.sleep(0.1)
        self.assert_closed(*self.clients)
        self.assertFalse(self.device.isConnected())

    async def test_reconnect_after_drop_keeps_new_client(self):
        await self.device.connect()
        self.clients[0].drop()
        self.assertTrue(await self.device.connect())
        await asyncio.sleep(0.1)
        self.assertTrue(self.device.isConnected())
        self.assert_closed(self.clients[0])
        self.assertFalse(self.clients[1].closed)

    async def test_cancelled_disconnect_still_closes(self):
        for delay in (0, 0.01, 0.03):
            await self.device.connect()
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(self.device.disconnect(), delay)
            await asyncio.sleep(0.1)
        self.assert_closed(*self.clients)

    async def test_connect_waits_for_cancelled_disconnect(self):
        await self.device.connect()
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(self.device.disconnect(), 0.01)
        self.assertTrue(await self.device.connect())
        self.assert_closed(self.clients[0])
        self.assertTrue(self.device.isConnected())

    async def test_drop_before_connect_returns(self):
        self.drop_during_connect = True
        await self.device.connect()
        await self.device.connect()
        await self.device.disconnect()
        self.assertEqual(len(self.clients), 2)
        self.assert_closed(*self.clients)

    async def test_failed_disconnect_is_retried(self):
        await self.device.connect()
        self.clients[0].fail_next = True
        with self.assertLogs(base_device._LOGGER, "WARNING"):
            await self.device.disconnect()
        self.clients[0].drop()
        await asyncio.sleep(0.1)
        self.assert_closed(*self.clients)

    async def test_client_that_cannot_be_closed_is_not_reused(self):
        base_device.DISCONNECT_TIMEOUT = 0.05
        self.addCleanup(setattr, base_device, "DISCONNECT_TIMEOUT", 30)
        for broken in ("raise", "hang"):
            with self.subTest(broken):
                await self.device.connect()
                old = self.clients[-1]
                old.broken = broken
                with self.assertLogs(base_device._LOGGER, "WARNING"):
                    await self.device.disconnect()
                    self.assertTrue(old.is_connected)
                    self.assertFalse(self.device.isConnected())
                    self.assertTrue(await self.device.connect())
                self.assertIsNot(self.clients[-1], old)
                self.assertTrue(self.device.isConnected())
                self.assertEqual(old.disconnects, 2)
                await self.device.disconnect()
                self.assert_closed(self.clients[-1])


class CalimaFanSpeedTests(unittest.IsolatedAsyncioTestCase):
    async def test_speeds_set_in_the_app_are_written_back(self):
        """Changing one speed writes all three (#164)."""
        fan = calima.Calima(None, "AA:BB:CC:DD:EE:FF", 0)
        written = []

        async def write(uuid, value):
            written.append(value)

        fan._writeUUID = write
        await fan.setFanSpeedSettings(2108, 2600, 1200)
        self.assertEqual(written, [calima.pack("<HHH", 2108, 2600, 1200)])


if __name__ == "__main__":
    unittest.main()
