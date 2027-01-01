"""How soon a fan that could not be reached is tried again."""

import datetime as dt

import pytest


@pytest.mark.parametrize(("scan_interval", "retry"), [(60, 120), (300, 300), (999, 300)])
async def test_failed_first_read_is_tried_again_within_5_minutes(
    fan, coordinator, scan_interval, retry
):
    coordinator._normal_poll_interval = scan_interval
    fan.reachable = False
    await coordinator.async_refresh()
    coordinator.setNormalPollMode()  # as after the first read at startup
    assert coordinator.update_interval == dt.timedelta(seconds=retry)
