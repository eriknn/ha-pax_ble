import contextlib
import datetime as dt
import logging

from typing import Optional

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .boost_state import (
    PAUSE_DEFAULT_SECONDS,
    boost_read_state,
    boost_write_state,
    pause_seconds,
    pause_write_state,
)
from .coordinator import BaseCoordinator
from .long_stop import (
    LONG_STOP_KEYS,
    LONG_STOP_OFF,
    interrupted_result,
    keep_running_settings,
    long_stop_ended,
    saved_settings,
)
from .devices.base_device import WriteRejectedError
from .devices.calima import Calima

_LOGGER = logging.getLogger(__name__)


class CalimaCoordinator(BaseCoordinator):
    _fan: Optional[Calima] = None  # This is basically a type hint

    def __init__(
        self, hass, device, model, mac, pin, scan_interval, scan_interval_fast
    ):
        """Initialize coordinator parent"""
        super().__init__(
            hass, device, model, scan_interval, scan_interval_fast
        )

        # Initialize correct fan
        _LOGGER.debug("Initializing Calima!")
        self._fan = Calima(hass, mac, pin)
        self._last_clock_sync_check: Optional[dt.datetime] = None

        # Pause length is local to HA, like the boost speed/time. The Pax app
        # always pauses for 15 minutes.
        self._state["pausesecwrite"] = PAUSE_DEFAULT_SECONDS

        # Long stop: see long_stop.py. The switch keeps the saved settings
        # and the interrupted flag over a restart.
        self._state["long_stop"] = 0
        self._state["long_stop_saved"] = None
        # True from before the first write of a stop or resume until after the
        # last. If a write fails, the fan has only some of the settings.
        self._state["long_stop_interrupted"] = False

    async def read_sensordata(self, disconnect=False) -> bool:
        _LOGGER.debug("Reading sensor data")
        try:
            # Make sure we are connected
            if not await self._safe_connect():
                _LOGGER.debug("Cannot read sensor data: not connected to %s", self.devicename)
                return False

            if (
                not await self._sync_clock_if_needed()
                and not await self._safe_connect()
            ):
                return False

            FanState = await self._fan.getState()  # Sensors
            BoostMode = await self._fan.getBoostMode()  # Sensors?

            if FanState is None:
                _LOGGER.debug("Could not read data")
                return False
            else:
                self._state["humidity"] = FanState.Humidity
                self._state["temperature"] = FanState.Temp
                self._state["light"] = FanState.Light
                self._state["rpm"] = FanState.RPM
                if FanState.RPM > 400:
                    self._state["flow"] = round(FanState.RPM * 0.05076 - 14, 2)
                else:
                    self._state["flow"] = 0
                # Boost at 0 rpm is the Pax app's pause; see boost_state.py.
                self._state.update(
                    boost_read_state(
                        BoostMode.OnOff,
                        BoostMode.Speed,
                        BoostMode.Seconds,
                        FanState.Mode,
                    )
                )

            if disconnect:
                await self._fan.disconnect()
            return True

        except Exception as e:
            _LOGGER.debug("Error reading sensor data from %s: %s", self.devicename, str(e))
            return False

    async def _sync_clock_if_needed(self, force: bool = False) -> bool:
        now = dt_util.now()
        if (
            not force
            and self._last_clock_sync_check is not None
            and now - self._last_clock_sync_check < dt.timedelta(minutes=10)
        ):
            return True

        try:
            fan_time = await self._fan.getTime()
            current_seconds = (
                (now.isoweekday() - 1) * 86400
                + now.hour * 3600
                + now.minute * 60
                + now.second
            )
            if (
                1 <= fan_time.DayOfWeek <= 7
                and 0 <= fan_time.Hour <= 23
                and 0 <= fan_time.Minute <= 59
                and 0 <= fan_time.Second <= 59
            ):
                fan_seconds = (
                    (fan_time.DayOfWeek - 1) * 86400
                    + fan_time.Hour * 3600
                    + fan_time.Minute * 60
                    + fan_time.Second
                )
                time_delta = abs(current_seconds - fan_seconds)
                time_delta = min(time_delta, 7 * 86400 - time_delta)

                if time_delta <= 120:
                    self._last_clock_sync_check = now
                    return True

            await self._fan.authorize()
            await self._fan.setTime(
                now.isoweekday(),
                now.hour,
                now.minute,
                now.second,
            )
            self._last_clock_sync_check = now
            _LOGGER.info(
                "Synced clock for %s from day=%s %02d:%02d:%02d to day=%s %02d:%02d:%02d",
                self.devicename,
                fan_time.DayOfWeek,
                fan_time.Hour,
                fan_time.Minute,
                fan_time.Second,
                now.isoweekday(),
                now.hour,
                now.minute,
                now.second,
            )
            return True
        except Exception as e:
            _LOGGER.warning("Unable to sync clock for %s: %s", self.devicename, str(e))
            return False

    async def _write_data(self, key, requested_value) -> bool:
        _LOGGER.debug("Write_Data: %s", key)
        try:
            # Make sure we are connected
            if not await self._safe_connect():
                _LOGGER.debug("Cannot write data: not connected to %s", self.devicename)
                return False

            if (
                not await self._sync_clock_if_needed()
                and not await self._safe_connect()
            ):
                return False

            # Authorize
            await self._fan.authorize()
            required_config_keys = {
                "fanspeed_humidity": (
                    "fanspeed_humidity",
                    "fanspeed_light",
                    "fanspeed_trickle",
                ),
                "fanspeed_light": (
                    "fanspeed_humidity",
                    "fanspeed_light",
                    "fanspeed_trickle",
                ),
                "fanspeed_trickle": (
                    "fanspeed_humidity",
                    "fanspeed_light",
                    "fanspeed_trickle",
                ),
                "lightsensorsettings_delayedstart": (
                    "lightsensorsettings_delayedstart",
                    "lightsensorsettings_runningtime",
                ),
                "lightsensorsettings_runningtime": (
                    "lightsensorsettings_delayedstart",
                    "lightsensorsettings_runningtime",
                ),
                "sensitivity_humidity": ("sensitivity_humidity", "sensitivity_light"),
                "sensitivity_light": ("sensitivity_humidity", "sensitivity_light"),
                "trickledays_weekdays": (
                    "trickledays_weekdays",
                    "trickledays_weekends",
                ),
                "trickledays_weekends": (
                    "trickledays_weekdays",
                    "trickledays_weekends",
                ),
                "silenthours_on": (
                    "silenthours_on",
                    "silenthours_starttime",
                    "silenthours_endtime",
                ),
                "silenthours_starttime": (
                    "silenthours_on",
                    "silenthours_starttime",
                    "silenthours_endtime",
                ),
                "silenthours_endtime": (
                    "silenthours_on",
                    "silenthours_starttime",
                    "silenthours_endtime",
                ),
                "heatdistributorsettings_temperaturelimit": (
                    "heatdistributorsettings_temperaturelimit",
                    "heatdistributorsettings_fanspeedbelow",
                    "heatdistributorsettings_fanspeedabove",
                ),
                "heatdistributorsettings_fanspeedbelow": (
                    "heatdistributorsettings_temperaturelimit",
                    "heatdistributorsettings_fanspeedbelow",
                    "heatdistributorsettings_fanspeedabove",
                ),
                "heatdistributorsettings_fanspeedabove": (
                    "heatdistributorsettings_temperaturelimit",
                    "heatdistributorsettings_fanspeedbelow",
                    "heatdistributorsettings_fanspeedabove",
                ),
            }

            if dependencies := required_config_keys.get(key):
                if not await self._ensure_config_keys(*dependencies):
                    return False
            self._state[key] = requested_value
            # What the fan has after this write. _state can also hold a change
            # to another setting that still waits to be written.
            written = {k: self._state[k] for k in dependencies or (key,)}

            # Write data
            match key:
                case "automatic_cycles":
                    await self._fan.setAutomaticCycles(
                        int(self._state["automatic_cycles"])
                    )
                case "boostmode":
                    # Use default values if not set up
                    if int(self._state["boostmodesecwrite"]) == 0:
                        self._state["boostmodespeedwrite"] = 2400
                        self._state["boostmodesecwrite"] = 600
                    await self._fan.setBoostMode(
                        int(self._state["boostmode"]),
                        int(self._state["boostmodespeedwrite"]),
                        int(self._state["boostmodesecwrite"]),
                    )
                    # Boost and pause share the boost characteristic, so a
                    # boost write also ends a pause.
                    self._state.update(
                        boost_write_state(
                            self._state["boostmode"],
                            self._state["boostmodesecwrite"],
                            self._state.get("state"),
                        )
                    )
                    # Refresh State and the remaining-time attributes now,
                    # not at the next poll.
                    self.async_update_listeners()
                case "pause":
                    # Same write as the Pax app's Pause button: boost at 0 rpm.
                    seconds = pause_seconds(self._state.get("pausesecwrite"))
                    await self._fan.setBoostMode(
                        int(self._state["pause"]), 0, seconds
                    )
                    self._state.update(
                        pause_write_state(
                            self._state["pause"],
                            seconds,
                            self._state.get("state"),
                        )
                    )
                    # Refresh State and the remaining-time attributes now,
                    # not at the next poll.
                    self.async_update_listeners()
                case "fanspeed_humidity" | "fanspeed_light" | "fanspeed_trickle":
                    await self._fan.setFanSpeedSettings(
                        int(self._state["fanspeed_humidity"]),
                        int(self._state["fanspeed_light"]),
                        int(self._state["fanspeed_trickle"]),
                    )
                case (
                    "lightsensorsettings_delayedstart"
                    | "lightsensorsettings_runningtime"
                ):
                    await self._fan.setLightSensorSettings(
                        int(self._state["lightsensorsettings_delayedstart"]),
                        int(self._state["lightsensorsettings_runningtime"]),
                    )
                case "sensitivity_humidity" | "sensitivity_light":
                    await self._fan.setSensorsSensitivity(
                        int(self._state["sensitivity_humidity"]),
                        int(self._state["sensitivity_light"]),
                    )
                case "trickledays_weekdays" | "trickledays_weekends":
                    await self._fan.setTrickleDays(
                        int(self._state["trickledays_weekdays"]),
                        int(self._state["trickledays_weekends"]),
                    )
                case "silenthours_on" | "silenthours_starttime" | "silenthours_endtime":
                    await self._fan.setSilentHours(
                        bool(self._state["silenthours_on"]),
                        self._state["silenthours_starttime"],
                        self._state["silenthours_endtime"],
                    )
                case "heatdistributorsettings_temperaturelimit" | "heatdistributorsettings_fanspeedbelow" | "heatdistributorsettings_fanspeedabove":
                    await self._fan.setHeatDistributor(
                        int(self._state["heatdistributorsettings_temperaturelimit"]),
                        int(self._state["heatdistributorsettings_fanspeedbelow"]),
                        int(self._state["heatdistributorsettings_fanspeedabove"]),
                    )
                case _:
                    return False

            if key in LONG_STOP_KEYS:
                if self._state["long_stop_interrupted"]:
                    # The user's new value replaces the saved one.
                    self._state["long_stop_saved"] = {
                        **self._state["long_stop_saved"],
                        key: int(written[key]),
                    }
                if self._check_long_stop_ended(written):
                    self.async_update_listeners()
            self.setFastPollMode()
            return True

        except WriteRejectedError as e:
            _LOGGER.warning("Could not change %s: %s", self.devicename, e)
            return False
        except Exception as e:
            _LOGGER.debug("Error writing data to %s: %s", self.devicename, str(e))
            return False
        finally:
            await self._fan.disconnect()

    async def set_long_stop(self, on: bool, save) -> None:
        """Start or end a long stop. See long_stop.py.

        save() is awaited before the first write, to store the saved settings.
        It raises if the integration was reloaded, and nothing is written.

        Raises HomeAssistantError if it fails: an automation must not go on as
        if the ventilation was stopped, or running again.
        """
        async with self._operation_lock:
            await self._set_long_stop(on, save)

    async def _set_long_stop(self, on: bool, save) -> None:
        if not on and not self._state["long_stop"]:
            return  # already off
        if not on:
            saved = saved_settings(self._state.get("long_stop_saved"))
            if saved is None:
                _LOGGER.warning(
                    "No saved settings to restore on %s, ending the stop "
                    "without changing the fan",
                    self.devicename,
                )
                self._end_long_stop()
                self.async_update_listeners()
                return

        try:
            if not await self._safe_connect():
                raise HomeAssistantError("cannot connect to the fan")

            if (
                not await self._sync_clock_if_needed()
                and not await self._safe_connect()
            ):
                raise HomeAssistantError("cannot connect to the fan")

            await self._fan.authorize()

            if on:
                if not self._state.get("long_stop"):
                    # Read the settings from the fan: the config is only
                    # polled once a day, so the cached values may predate a
                    # change made in the Pax app.
                    saved = saved_settings(await self._read_long_stop_settings())
                    if saved is None:
                        raise HomeAssistantError("unexpected settings on the fan")
                    # Mark the stop before writing, so a write that fails
                    # halfway is retried with these settings rather than
                    # saving the half-written ones.
                    self._state["long_stop_saved"] = saved
                    self._state["long_stop"] = 1

            self._state["long_stop_interrupted"] = True
            await save()

            if on:
                # A running boost or pause would end on its own, but the
                # switch should mean the fan is stopped now.
                if self._state.get("boostmode") or self._state.get("pause"):
                    await self._fan.setBoostMode(
                        0,
                        int(self._state["boostmodespeedwrite"]),
                        int(self._state["boostmodesecwrite"]),
                    )
                    self._state.update(
                        boost_write_state(
                            0,
                            self._state["boostmodesecwrite"],
                            self._state.get("state"),
                        )
                    )
                values = LONG_STOP_OFF
            else:
                values = saved

            await self._fan.setTrickleDays(
                values["trickledays_weekdays"], values["trickledays_weekends"]
            )
            await self._fan.setSensorsSensitivity(
                values["sensitivity_humidity"], values["sensitivity_light"]
            )
            await self._fan.setAutomaticCycles(values["automatic_cycles"])
            self._state.update(values)
            self._state["long_stop_interrupted"] = False

            if not on:
                self._end_long_stop()
            self.async_update_listeners()
            self.setFastPollMode()

        except Exception as e:
            # Read the settings at the next poll, to see what was written. Do
            # it now if the link is still up, so that the switch is right.
            self._last_config_timestamp = None
            if self._state["long_stop_interrupted"] and self._fan.isConnected():
                with contextlib.suppress(Exception):
                    self._check_long_stop_interrupted(
                        await self._read_long_stop_settings()
                    )
            self.async_update_listeners()
            raise HomeAssistantError(
                f"Could not turn Stop {'on' if on else 'off'} "
                f"for {self.devicename}: {e}"
            ) from e
        finally:
            await self._fan.disconnect()

    def restore_long_stop(self, saved, interrupted=False) -> None:
        """Restore a long stop that was on before Home Assistant restarted."""
        settings = saved_settings(saved, limit=True)
        if settings is None:
            return
        self._state["long_stop"] = 1
        self._state["long_stop_saved"] = settings
        self._state["long_stop_interrupted"] = bool(interrupted)

    def _end_long_stop(self) -> None:
        self._state["long_stop"] = 0
        self._state["long_stop_saved"] = None
        self._state["long_stop_interrupted"] = False

    async def _read_long_stop_settings(self) -> dict[str, int]:
        """Read the settings that can start the fan."""
        trickle = await self._fan.getTrickleDays()
        sensitivity = await self._fan.getSensorsSensitivity()
        settings = {
            "trickledays_weekdays": trickle.Weekdays,
            "trickledays_weekends": trickle.Weekends,
            "sensitivity_humidity": sensitivity.Humidity,
            "sensitivity_light": sensitivity.Light,
            "automatic_cycles": await self._fan.getAutomaticCycles(),
        }
        self._state.update(settings)
        return settings

    def _check_long_stop_interrupted(self, settings) -> None:
        """Finish an interrupted stop or resume if all of it was written.

        settings are all of them, just read from the fan. Not _state: it can
        hold a change that is not written yet.
        """
        if not self._state["long_stop_interrupted"]:
            return
        saved = keep_running_settings(self._state["long_stop_saved"], settings)
        self._state["long_stop_saved"] = saved
        match interrupted_result(saved, settings):
            case "stopped":
                self._state["long_stop_interrupted"] = False
            case "resumed":
                self._end_long_stop()

    def _check_long_stop_ended(self, settings) -> bool:
        """End the long stop if one of its settings was turned back on.

        settings are those just read from or written to the fan.
        """
        # After an interrupted stop or resume some settings are on because
        # they were not written, and the saved ones are still needed.
        if self._state["long_stop_interrupted"]:
            return False
        if not long_stop_ended(self._state.get("long_stop"), settings):
            return False
        _LOGGER.info(
            "A setting that starts %s was turned on, ending the long stop",
            self.devicename,
        )
        self._end_long_stop()
        return True

    async def _ensure_config_keys(self, *keys: str) -> bool:
        try:
            match keys[0]:
                case "fanspeed_humidity":
                    settings = await self._fan.getFanSpeedSettings()
                    self._state["fanspeed_humidity"] = settings.Humidity
                    self._state["fanspeed_light"] = settings.Light
                    self._state["fanspeed_trickle"] = settings.Trickle
                case "lightsensorsettings_delayedstart":
                    settings = await self._fan.getLightSensorSettings()
                    self._state["lightsensorsettings_delayedstart"] = (
                        settings.DelayedStart
                    )
                    self._state["lightsensorsettings_runningtime"] = (
                        settings.RunningTime
                    )
                case "sensitivity_humidity":
                    settings = await self._fan.getSensorsSensitivity()
                    self._state["sensitivity_humidity"] = settings.Humidity
                    self._state["sensitivity_light"] = settings.Light
                case "trickledays_weekdays":
                    settings = await self._fan.getTrickleDays()
                    self._state["trickledays_weekdays"] = settings.Weekdays
                    self._state["trickledays_weekends"] = settings.Weekends
                case "silenthours_on":
                    settings = await self._fan.getSilentHours()
                    self._state["silenthours_on"] = settings.On
                    self._state["silenthours_starttime"] = dt.time(
                        settings.StartingHour, settings.StartingMinute
                    )
                    self._state["silenthours_endtime"] = dt.time(
                        settings.EndingHour, settings.EndingMinute
                    )
                case "heatdistributorsettings_temperaturelimit":
                    settings = await self._fan.getHeatDistributor()
                    self._state["heatdistributorsettings_temperaturelimit"] = (
                        settings.TemperatureLimit
                    )
                    self._state["heatdistributorsettings_fanspeedbelow"] = (
                        settings.FanSpeedBelow
                    )
                    self._state["heatdistributorsettings_fanspeedabove"] = (
                        settings.FanSpeedAbove
                    )
                case _:
                    return False
        except Exception as e:
            _LOGGER.debug(
                "Error refreshing config group for %s: %s",
                self.devicename,
                str(e),
            )
            return False

        missing = [key for key in keys if self._state.get(key) is None]
        if missing:
            _LOGGER.warning(
                "Missing config values for %s after refresh: %s",
                self.devicename,
                ", ".join(missing),
            )
            return False
        return True

    async def read_configdata(self, disconnect=False) -> bool:
        try:
            # Make sure we are connected
            if not await self._safe_connect():
                raise Exception("Not connected!")

            if (
                not await self._sync_clock_if_needed(force=True)
                and not await self._safe_connect()
            ):
                raise Exception("Not connected after clock sync failure")

            FanMode = await self._fan.getMode()  # Configurations
            self._state["mode"] = FanMode

            FanSpeeds = await self._fan.getFanSpeedSettings()  # Configuration
            self._state["fanspeed_humidity"] = FanSpeeds.Humidity
            self._state["fanspeed_light"] = FanSpeeds.Light
            self._state["fanspeed_trickle"] = FanSpeeds.Trickle

            HeatDistributorSettings = await self._fan.getHeatDistributor()  # Configuration
            self._state["heatdistributorsettings_temperaturelimit"] = (
                HeatDistributorSettings.TemperatureLimit
            )
            self._state["heatdistributorsettings_fanspeedbelow"] = (
                HeatDistributorSettings.FanSpeedBelow
            )
            self._state["heatdistributorsettings_fanspeedabove"] = (
                HeatDistributorSettings.FanSpeedAbove
            )

            LightSensorSettings = await self._fan.getLightSensorSettings()  # Configuration
            self._state["lightsensorsettings_delayedstart"] = (
                LightSensorSettings.DelayedStart
            )
            self._state["lightsensorsettings_runningtime"] = LightSensorSettings.RunningTime

            SilentHours = await self._fan.getSilentHours()  # Configuration
            self._state["silenthours_on"] = SilentHours.On
            self._state["silenthours_starttime"] = dt.time(
                SilentHours.StartingHour, SilentHours.StartingMinute
            )
            self._state["silenthours_endtime"] = dt.time(
                SilentHours.EndingHour, SilentHours.EndingMinute
            )

            settings = await self._read_long_stop_settings()  # Configuration
            self._check_long_stop_interrupted(settings)
            self._check_long_stop_ended(settings)

            if disconnect:
                await self._fan.disconnect()
            return True

        except Exception as e:
            _LOGGER.debug("Error reading config data from %s: %s", self.devicename, str(e))
            return False
