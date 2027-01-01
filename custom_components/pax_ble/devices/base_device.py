from .characteristics import *

from homeassistant.components import bluetooth
from struct import pack, unpack
import datetime
from bleak.exc import BleakError
import binascii
from collections import namedtuple
import logging
import asyncio
from bleak_retry_connector import (
    clear_cache,
    establish_connection,
    BleakClientWithServiceCache,
)


_LOGGER = logging.getLogger(__name__)

Time = namedtuple("Time", "DayOfWeek Hour Minute Second")
BoostMode = namedtuple("BoostMode", "OnOff Speed Seconds")

# Limit for closing a client, so one that never answers cannot block the fan
# for good. Longer than bleak (10 s) and ESPHome proxies (25 s) need.
DISCONNECT_TIMEOUT = 30


class WriteRejectedError(Exception):
    """The fan did not change the setting, although the connection works."""


class BaseDevice:
    def __init__(self, hass, mac, pin):
        self._hass = hass
        self._mac = mac
        self._pin = pin
        self._client: BleakClientWithServiceCache | None = None
        # The client whose disconnect() failed. It can still report that it is
        # connected, but it must not be used again.
        self._close_failed: BleakClientWithServiceCache | None = None
        self._connect_lock = asyncio.Lock()
        # What the fan last said about the PIN. None until it was asked.
        self._pin_confirmed: bool | None = None
        # Characteristic UUIDs (centralized in characteristics.py ideally)
        self.chars = {
            CHARACTERISTIC_APPEARANCE: "00002a01-0000-1000-8000-00805f9b34fb",  # Not used
            CHARACTERISTIC_BOOST: "118c949c-28c8-4139-b0b3-36657fd055a9",
            CHARACTERISTIC_CLOCK: "6dec478e-ae0b-4186-9d82-13dda03c0682",
            CHARACTERISTIC_DEVICE_NAME: "00002a00-0000-1000-8000-00805f9b34fb",  # Not used
            CHARACTERISTIC_FACTORY_SETTINGS_CHANGED: "63b04af9-24c0-4e5d-a69c-94eb9c5707b4",
            CHARACTERISTIC_FAN_DESCRIPTION: "b85fa07a-9382-4838-871c-81d045dcc2ff",
            CHARACTERISTIC_FIRMWARE_REVISION: "00002a26-0000-1000-8000-00805f9b34fb",  # Not used
            CHARACTERISTIC_HARDWARE_REVISION: "00002a27-0000-1000-8000-00805f9b34fb",  # Not used
            CHARACTERISTIC_SOFTWARE_REVISION: "00002a28-0000-1000-8000-00805f9b34fb",  # Not used
            CHARACTERISTIC_LED: "8b850c04-dc18-44d2-9501-7662d65ba36e",
            CHARACTERISTIC_MANUFACTURER_NAME: "00002a29-0000-1000-8000-00805f9b34fb",  # Not used
            CHARACTERISTIC_MODE: "90cabcd1-bcda-4167-85d8-16dcd8ab6a6b",
            CHARACTERISTIC_MODEL_NUMBER: "00002a24-0000-1000-8000-00805f9b34fb",  # Not used
            CHARACTERISTIC_PIN_CODE: "4cad343a-209a-40b7-b911-4d9b3df569b2",
            CHARACTERISTIC_PIN_CONFIRMATION: "d1ae6b70-ee12-4f6d-b166-d2063dcaffe1",
            CHARACTERISTIC_RESET: "ff5f7c4f-2606-4c69-b360-15aaea58ad5f",
            CHARACTERISTIC_SENSOR_DATA: "528b80e8-c47a-4c0a-bdf1-916a7748f412",
            CHARACTERISTIC_SERIAL_NUMBER: "00002a25-0000-1000-8000-00805f9b34fb",  # Not used
            CHARACTERISTIC_STATUS: "25a824ad-3021-4de9-9f2f-60cf8d17bded",
        }

    def _handle_disconnect(self, client):
        """Handle unexpected disconnection.

        Reconnection is handled lazily on the next poll cycle.

        The dropped client still has to be closed: on BlueZ, bleak keeps the
        client's D-Bus connection open until disconnect() is called on it
        (hbldh/bleak#2065). Only discarding it leaks one connection per drop,
        until dbus-daemon refuses new ones (256 per user by default).
        """
        if client is not self._client:
            # Not a drop: disconnect() is already closing this client.
            return
        _LOGGER.debug("Device %s disconnected, will reconnect on next poll", self._mac)
        self._client = None
        self._hass.async_create_background_task(
            self._release_client(client), f"pax_ble release {self._mac}"
        )

    async def _release_client(self, client) -> None:
        """Close a client whose device dropped the link."""
        # Serialized with connect(): an ESPHome proxy disconnects by address,
        # so a late disconnect could hit the next connection.
        async with self._connect_lock:
            try:
                await asyncio.wait_for(client.disconnect(), DISCONNECT_TIMEOUT)
            except Exception as err:
                _LOGGER.debug("Error releasing dropped client %s: %s", self._mac, err)

    async def authorize(self):
        await self.setAuth(self._pin)


    def _reachability(self) -> str:
        """Say which adapters and proxies hear the fan, and how strong its signal is.

        Only for log messages: the text depends on the Home Assistant version.
        """
        address = self._mac.upper()
        try:
            # New in Home Assistant 2026.6. It also tells about connection slots.
            # https://contributors.home-assistant.io/core/integrations/bluetooth/
            if hasattr(bluetooth, "async_address_reachability_diagnostics"):
                return bluetooth.async_address_reachability_diagnostics(
                    self._hass,
                    address,
                    bluetooth.BluetoothReachabilityIntent.CONNECTION,
                )
            # Remove this when hacs.json requires Home Assistant 2026.6 or newer.
            heard_by = bluetooth.async_scanner_devices_by_address(
                self._hass, address, connectable=True
            )
            return (
                "; ".join(
                    f"{device.scanner.name} (rssi={device.advertisement.rssi})"
                    for device in heard_by
                )
                or "not heard by any adapter or proxy that can connect"
            )
        except Exception as err:  # must not hide why the connection failed
            return f"reachability unknown: {err!r}"

    async def connect(self, timeout: int = 45, use_services_cache: bool = True) -> bool:
        """Establish a reliable connection using bleak-retry-connector.

        use_services_cache=False forces a fresh service discovery - used by
        the validation-recovery path, where a stale cache may be the reason
        the previous connection failed the membership check.
        """
        async with self._connect_lock:
            # Already connected (or another caller just connected while we waited)?
            if self.isConnected():
                return True

            # A dead client can still be here if the link dropped before
            # connect() stored it, or if closing it failed. Close it now:
            # overwriting it would leak its D-Bus connection.
            await self._close_client()

            try:
                device = bluetooth.async_ble_device_from_address(self._hass, self._mac.upper())
                if not device:
                    raise BleakError(f"Device {self._mac} not found")

                self._client = await establish_connection(
                    BleakClientWithServiceCache,
                    device,
                    name=getattr(self, "name", self._mac),
                    disconnected_callback=self._handle_disconnect,
                    use_services_cache=use_services_cache,
                    max_attempts=5,
                    retry_interval=1.0,
                    timeout=timeout,
                )
                _LOGGER.debug("Connected to %s", self._mac)
                return True
            except Exception as err:
                _LOGGER.warning(
                    "Failed to connect %s: %s (%s)",
                    self._mac,
                    err,
                    self._reachability(),
                )
                self._client = None
                return False

    async def disconnect(self) -> None:
        # Shielded: closing takes seconds on BlueZ, and callers run under
        # timeouts. A cancelled close would leave the client's D-Bus
        # connection open with nothing left to close it. The task keeps the
        # lock until it is done, so the next connect() waits for it.
        await asyncio.shield(
            self._hass.async_create_background_task(
                self._locked_disconnect(), f"pax_ble disconnect {self._mac}"
            )
        )

    async def _locked_disconnect(self) -> None:
        # Serialized with connect(): an unsynchronized disconnect can
        # interleave with a connect() that has not yet assigned _client,
        # miss the fresh connection entirely, and leave it up while the
        # caller believes the device is disconnected.
        async with self._connect_lock:
            await self._close_client()

    async def _close_client(self) -> None:
        """Close the current client. The caller holds _connect_lock."""
        # Cleared first, so _handle_disconnect can tell this from a drop.
        client, self._client = self._client, None
        failed_before, self._close_failed = self._close_failed, None
        if client:
            try:
                await asyncio.wait_for(client.disconnect(), DISCONNECT_TIMEOUT)
            except BaseException as e:
                # Not closed: keep it, so a later drop, disconnect() or
                # connect() closes it. Only once: after a second failure, give
                # it up, so that it cannot stop the fan from reconnecting.
                if client is not failed_before:
                    self._client = self._close_failed = client
                if not isinstance(e, Exception):
                    raise  # cancelled
                _LOGGER.warning("Error disconnecting %s: %r", self._mac, e)

    async def _with_disconnect_on_error(self, coro):
        try:
            return await coro
        except Exception:
            _LOGGER.debug("GATT operation failed; disconnecting", exc_info=True)
            await self.disconnect()
            raise

    async def pair(self) -> str:
        raise NotImplementedError("Pairing not availiable for this device type.")

    def isConnected(self) -> bool:
        return (
            self._client is not None
            and self._client is not self._close_failed
            and self._client.is_connected
        )

    async def validate_connection(self) -> bool:
        """Validate the connection without touching GAP Device Name.

        BlueZ deliberately hides the GAP service (0x1800) from GATT clients,
        so on any connection routed through a local adapter the Device Name
        characteristic is absent from the service collection and a read of it
        raises instantly - failing validation on a healthy connection.
        Connections via ESPHome proxies expose it and passed, so failures
        tracked which radio won the routing race rather than any real fault.

        Check membership of the fan's own SENSOR_DATA characteristic instead:
        it lives in the Pax service, which no backend filters, and the check
        is local. A genuinely dead link is still caught by the GATT operation
        that follows, whose error path disconnects.

        On failure the link is TORN DOWN, never abandoned: dropping the
        client object while the ACL stays up leaves the fan captive to a
        dead connection on BlueZ (these devices hold one link), so every
        retry fails until the ACL times out - the post-reload hang. And
        because a stale BlueZ service cache can hide SENSOR_DATA from a
        perfectly healthy fan, the cache is cleared and the connection
        retried ONCE before failure is declared. clear_cache() is
        best-effort: it is a BlueZ-side fix, and backends without a cache
        (ESPHome proxies) pass straight through to the retry.
        """
        if not self.isConnected():
            return False
        if self._sensor_data_present():
            return True

        # INFO, not WARNING: this fires on transient misses that recover on
        # the retry below. The WARNING belongs to the retry being exhausted.
        _LOGGER.info(
            "Validation failed for %s - disconnecting and clearing the GATT "
            "cache, then retrying once",
            self._mac,
        )
        await self.disconnect()
        cache_cleared = False
        try:
            # clear_cache() reports failure by returning False rather than
            # raising, and is a no-op on backends without a cache (ESPHome
            # proxies, non-Linux hosts).
            cache_cleared = bool(await clear_cache(self._mac))
        except Exception:
            _LOGGER.debug(
                "clear_cache raised for %s", self._mac, exc_info=True
            )
        if not cache_cleared:
            _LOGGER.debug(
                "GATT cache for %s was not cleared - no cache on this "
                "backend, or the clear failed",
                self._mac,
            )
        # Fresh service discovery on the retry: if the cache did not clear,
        # use_services_cache=True would hand back the same stale service
        # collection that just failed the membership check; if it did clear,
        # the flag makes no difference. Either way the cache has nothing to
        # offer this path.
        if not await self.connect(use_services_cache=False):
            return False
        if self._sensor_data_present():
            _LOGGER.info(
                "Validation recovered for %s after reconnect (cache "
                "cleared: %s)",
                self._mac,
                cache_cleared,
            )
            return True
        # Still invalid on a fresh connection and discovery: a real fault.
        # Tear this link down too - leaving it up would recreate the
        # zombie this path exists to prevent.
        _LOGGER.warning(
            "Validation for %s still failing after reconnect (cache "
            "cleared: %s) - tearing the link down",
            self._mac,
            cache_cleared,
        )
        await self.disconnect()
        return False

    def _sensor_data_present(self) -> bool:
        """Local membership check for the fan's SENSOR_DATA characteristic."""
        try:
            present = (
                self._client.services.get_characteristic(
                    self.chars[CHARACTERISTIC_SENSOR_DATA]
                )
                is not None
            )
            if not present:
                # Keep the specific cause visible - without this line the
                # missing characteristic collapses into the generic
                # validation-failure messages.
                _LOGGER.debug(
                    "SENSOR_DATA characteristic not in service collection "
                    "for %s",
                    self._mac,
                )
            return present
        except Exception as e:
            _LOGGER.debug(
                "Connection validation failed for %s: %s", self._mac, e
            )
            return False

    def _bToStr(self, val) -> str:
        return binascii.b2a_hex(val).decode("utf-8")

    async def _readUUID(self, uuid) -> bytearray:
        if not self._client:
            raise BleakError("Client not initialized")
        return await self._with_disconnect_on_error(
            self._client.read_gatt_char(uuid)
        )

    async def _readHandle(self, handle) -> bytearray:
        if not self._client:
            raise BleakError("Client not initialized")
        return await self._with_disconnect_on_error(
            self._client.read_gatt_char(handle)
        )

    async def _writeUUID(self, uuid, data) -> None:
        if not self._client:
            raise BleakError("Client not initialized")
        # With a wrong PIN some fans refuse a write. Others acknowledge it and
        # ignore it, so look whether the setting changed. Do not skip the write:
        # some fans say that a correct PIN is wrong.
        verify = self._pin_confirmed is False and uuid not in (
            self.chars[CHARACTERISTIC_PIN_CODE],
            self.chars[CHARACTERISTIC_CLOCK],  # never stands still
            self.chars[CHARACTERISTIC_RESET],
        )
        # The boost characteristic ends with the remaining time.
        size = 3 if uuid == self.chars[CHARACTERISTIC_BOOST] else len(data)
        before = bytes(await self._readUUID(uuid))[:size] if verify else None
        try:
            await self._client.write_gatt_char(uuid, data, response=True)
        except Exception as err:
            # Local adapters and proxies raise different errors, but all of them
            # have these words.
            if verify and "not permitted" in str(err).lower():
                raise WriteRejectedError(
                    "the fan refused the change, check the PIN"
                ) from err
            _LOGGER.debug("GATT operation failed; disconnecting", exc_info=True)
            await self.disconnect()
            raise
        if verify and before != data[:size]:
            if bytes(await self._readUUID(uuid))[:size] == before:
                raise WriteRejectedError("the fan ignored the change, check the PIN")

    # --- Generic GATT Characteristics
    async def getDeviceName(self) -> str:
        # return (await self._readHandle(0x2)).decode("ascii")
        return (await self._readUUID(self.chars[CHARACTERISTIC_DEVICE_NAME])).decode(
            "ascii"
        )

    async def getModelNumber(self) -> str:
        # return (await self._readHandle(0xD)).decode("ascii")
        return (await self._readUUID(self.chars[CHARACTERISTIC_MODEL_NUMBER])).decode(
            "ascii"
        )

    async def getSerialNumber(self) -> str:
        # return (await self._readHandle(0xB)).decode("ascii")
        return (await self._readUUID(self.chars[CHARACTERISTIC_SERIAL_NUMBER])).decode(
            "ascii"
        )

    async def getHardwareRevision(self) -> str:
        # return (await self._readHandle(0xF)).decode("ascii")
        return (
            await self._readUUID(self.chars[CHARACTERISTIC_HARDWARE_REVISION])
        ).decode("ascii")

    async def getFirmwareRevision(self) -> str:
        # return (await self._readHandle(0x11)).decode("ascii")
        return (
            await self._readUUID(self.chars[CHARACTERISTIC_FIRMWARE_REVISION])
        ).decode("ascii")

    async def getSoftwareRevision(self) -> str:
        # return (await self._readHandle(0x13)).decode("ascii")
        return (
            await self._readUUID(self.chars[CHARACTERISTIC_SOFTWARE_REVISION])
        ).decode("ascii")

    async def getManufacturer(self) -> str:
        # return (await self._readHandle(0x15)).decode("ascii")
        return (
            await self._readUUID(self.chars[CHARACTERISTIC_MANUFACTURER_NAME])
        ).decode("ascii")

    # --- Onwards to PAX characteristics
    async def setAuth(self, pin) -> bool:
        """Send the PIN. Return True if the fan confirms it."""
        # Never log the PIN: users post their debug logs.
        _LOGGER.debug("Sending the PIN to %s", self._mac)
        await self._writeUUID(self.chars[CHARACTERISTIC_PIN_CODE], pack("<I", int(pin)))

        self._pin_confirmed = await self.checkAuth()
        _LOGGER.debug("Authorized: %s", self._pin_confirmed)
        return self._pin_confirmed

    async def getAuth(self) -> int:
        v = unpack("<I", await self._readUUID(self.chars[CHARACTERISTIC_PIN_CODE]))
        return v[0]

    async def checkAuth(self) -> bool:
        v = unpack(
            "<b", await self._readUUID(self.chars[CHARACTERISTIC_PIN_CONFIRMATION])
        )
        return bool(v[0])

    async def setAlias(self, name) -> None:
        await self._writeUUID(
            self.chars[CHARACTERISTIC_FAN_DESCRIPTION],
            pack("20s", bytearray(name, "utf-8")),
        )

    async def getAlias(self) -> str:
        return await self._readUUID(self.chars[CHARACTERISTIC_FAN_DESCRIPTION]).decode(
            "utf-8"
        )

    async def getIsClockSet(self) -> str:
        return self._bToStr(await self._readUUID(self.chars[CHARACTERISTIC_STATUS]))

    async def getFactorySettingsChanged(self) -> bool:
        v = unpack(
            "<?",
            await self._readUUID(self.chars[CHARACTERISTIC_FACTORY_SETTINGS_CHANGED]),
        )
        return v[0]

    async def getLed(self) -> str:
        return self._bToStr(await self._readUUID(self.chars[CHARACTERISTIC_LED]))

    async def setTime(self, dayofweek, hour, minute, second) -> None:
        await self._writeUUID(
            self.chars[CHARACTERISTIC_CLOCK],
            pack("<4B", dayofweek, hour, minute, second),
        )

    async def getTime(self) -> Time:
        return Time._make(
            unpack("<BBBB", await self._readUUID(self.chars[CHARACTERISTIC_CLOCK]))
        )

    async def setTimeToNow(self) -> None:
        now = datetime.datetime.now()
        await self.setTime(now.isoweekday(), now.hour, now.minute, now.second)

    async def getReset(self):  # Should be write
        return await self._readUUID(self.chars[CHARACTERISTIC_RESET])

    async def resetDevice(self):  # Dangerous
        await self._writeUUID(self.chars[CHARACTERISTIC_RESET], pack("<I", 120))

    async def resetValues(self):  # Dangerous
        await self._writeUUID(self.chars[CHARACTERISTIC_RESET], pack("<I", 85))

    ####################################
    #### COMMON FAN SPECIFIC VALUES ####
    ####################################
    async def getBoostMode(self) -> BoostMode:
        v = unpack("<BHH", await self._readUUID(self.chars[CHARACTERISTIC_BOOST]))
        return BoostMode._make(v)

    async def setBoostMode(self, on, speed, seconds) -> None:
        if not on:
            speed = 0
            seconds = 0

        await self._writeUUID(
            self.chars[CHARACTERISTIC_BOOST], pack("<BHH", on, speed, seconds)
        )

    async def getMode(self) -> str:
        v = unpack("<B", await self._readUUID(self.chars[CHARACTERISTIC_MODE]))
        if v[0] == 0:
            return "MultiMode"
        elif v[0] == 1:
            return "DraftShutterMode"
        elif v[0] == 2:
            return "WallSwitchExtendedRuntimeMode"
        elif v[0] == 3:
            return "WallSwitchNoExtendedRuntimeMode"
        elif v[0] == 4:
            return "HeatDistributionMode"
        else:
            return "Unknown: " + str(v[0])
