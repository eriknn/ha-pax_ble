"""The warning about a failed connection says which adapters hear the fan."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.components import bluetooth

from .conftest import MAC

MANAGER = "homeassistant.components.bluetooth.api._get_manager"
NEW_API = hasattr(bluetooth, "async_address_reachability_diagnostics")


class Manager:
    """Bluetooth manager of Home Assistant, as far as the warning uses it."""

    def __init__(self, *signals):
        self.signals = signals

    def async_scanner_devices_by_address(self, address, connectable):
        assert (address, connectable) == (MAC.upper(), True)
        return [
            SimpleNamespace(
                scanner=SimpleNamespace(name=name),
                advertisement=SimpleNamespace(rssi=rssi),
            )
            for name, rssi in self.signals
        ]

    def async_address_reachability_diagnostics(self, address, intent):
        assert address == MAC.upper()
        assert intent is bluetooth.BluetoothReachabilityIntent.CONNECTION
        return "text from Home Assistant"


async def _warning(coordinator, caplog):
    await coordinator._fan.disconnect()
    caplog.clear()
    assert await coordinator._fan.connect() is False
    (record,) = [r for r in caplog.records if "Failed to connect" in r.message]
    return record.message


@pytest.mark.parametrize(
    ("signals", "expected"),
    [
        ((("hci0", -91), ("proxy", -59)), "hci0 (rssi=-91); proxy (rssi=-59)"),
        ((), "not heard by any adapter or proxy that can connect"),
    ],
)
async def test_signal_before_2026_6(
    fan, coordinator, caplog, monkeypatch, signals, expected
):
    monkeypatch.delattr(
        bluetooth, "async_address_reachability_diagnostics", raising=False
    )
    fan.reachable = False
    with patch(MANAGER, return_value=Manager(*signals)):
        message = await _warning(coordinator, caplog)
    assert message == f"Failed to connect {MAC}: unreachable ({expected})"


@pytest.mark.skipif(not NEW_API, reason="new in Home Assistant 2026.6")
async def test_text_from_home_assistant(fan, coordinator, caplog):
    fan.reachable = False
    with patch(MANAGER, return_value=Manager()):
        message = await _warning(coordinator, caplog)
    assert message.endswith("unreachable (text from Home Assistant)")


async def test_error_in_the_text_does_not_hide_the_reason(fan, coordinator, caplog):
    fan.reachable = False
    with patch(MANAGER, side_effect=RuntimeError("no Bluetooth")):
        message = await _warning(coordinator, caplog)
    assert "unreachable (reachability unknown: RuntimeError" in message
