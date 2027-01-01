"""Config flow to configure Pax integration"""

import logging
import voluptuous as vol

from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from types import SimpleNamespace
from typing import Any

from .devices.base_device import BaseDevice

from homeassistant.const import CONF_DEVICES
from .const import (
    CONF_ACTION,
    CONF_ADD_DEVICE,
    CONF_WRONG_PIN_SELECTOR,
    CONF_EDIT_DEVICE,
    CONF_REMOVE_DEVICE,
)
from .const import (
    DOMAIN,
    CONF_NAME,
    CONF_MODEL,
    CONF_MAC,
    CONF_PIN,
    CONF_SCAN_INTERVAL,
    CONF_SCAN_INTERVAL_FAST,
)
from .const import DEFAULT_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL_FAST
from .const import DeviceModel
from .device_lookup import device_in_map
from .helpers import getCoordinator

CONFIG_ENTRY_NAME = "Pax BLE"
SELECTED_DEVICE = "selected_device"

DEVICE_DATA = {
    CONF_NAME: "",
    CONF_MODEL: "",
    CONF_MAC: "",
    CONF_PIN: "",
    CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
    CONF_SCAN_INTERVAL_FAST: DEFAULT_SCAN_INTERVAL_FAST,
}

_LOGGER = logging.getLogger(__name__)


def clean_pin(pin: str) -> str | None:
    """Return the PIN as the fan takes it, or None if it cannot be one.

    Blank means that the user has no PIN. The fan can then only be read.
    """
    pin = pin.strip() or "0"
    if pin.isascii() and pin.isdigit() and int(pin) <= 0xFFFFFFFF:
        return pin
    return None


async def check_pin(hass: HomeAssistant, mac: str, pin: str) -> bool | None:
    """Ask the fan whether the PIN is right. None if it does not answer."""
    fan = BaseDevice(hass, mac, pin)
    if not await fan.connect():
        return None
    try:
        return await fan.setAuth(pin)
    except Exception as err:
        _LOGGER.warning("Could not check the PIN of %s: %s", mac, err)
        return None
    finally:
        # Always: the fan takes one connection, and nothing else closes it.
        await fan.disconnect()


class PaxConfigFlowHandler(ConfigFlow, domain=DOMAIN):
    VERSION = 2

    def __init__(self):
        self.device_data = DEVICE_DATA.copy()  # Data of "current" device
        self.config_entry = None
        self.accept_wrong_pin = False

    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Get the options flow for this handler."""
        return PaxOptionsFlowHandler()

    def get_pax_config_entry(self, entry_title: str) -> ConfigEntry:
        if self.hass is not None:
            config_entries = self.hass.config_entries.async_entries(DOMAIN)
            for entry in config_entries:
                # The user can rename the entry, so check its unique id too.
                if entry_title in (entry.unique_id, entry.title):
                    return entry

    def device_exists(self, device_key: str) -> bool:
        self.config_entry = self.get_pax_config_entry(CONFIG_ENTRY_NAME)
        if self.config_entry is None:
            return False
        return device_in_map(
            self.config_entry.data.get(CONF_DEVICES), device_key, dr.format_mac
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle a flow initialized by the user, adding the integration."""
        errors = {}

        """Only one instance of the integration is allowed"""
        await self.async_set_unique_id(CONFIG_ENTRY_NAME)
        self._abort_if_unique_id_configured()

        return self.async_create_entry(title=CONFIG_ENTRY_NAME, data={CONF_DEVICES: {}})

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> FlowResult:
        """Handle a flow initialized by bluetooth discovery."""
        _LOGGER.debug("Discovered device: %s", discovery_info.address)
        self.device_data[CONF_MAC] = dr.format_mac(discovery_info.address)
        self.device_data[CONF_NAME] = discovery_info.name
        self.device_data[CONF_MODEL] = self.try_get_model(discovery_info.name)
        # Fans of the same model share one Bluetooth name. Show the end of the
        # address, so the PIN can be matched to the right fan.
        self.context["title_placeholders"] = {
            "name": f"{discovery_info.name} ({discovery_info.address[-5:]})"
        }

        """Abort if we already have a discovery in process for this device"""
        await self.async_set_unique_id(self.device_data[CONF_MAC])
        self._abort_if_unique_id_configured()

        """Abort if this device is already configured"""
        if self.device_exists(self.device_data[CONF_MAC]):
            _LOGGER.debug("Aborting because device exists!")
            return self.async_abort(
                reason="device_already_configured",
                description_placeholders={"dev_name": self.device_data[CONF_MAC]},
            )

        return await self.async_step_add_device()

    def try_get_model(self, name: str) -> DeviceModel | None:
        for model in DeviceModel:
            if model.value.lower() in name.lower():
                return model
        # The inVENTer Pulsar works with the Svara model. Store it as Svara, not
        # as its own DeviceModel: all fans share one config entry, so a stored
        # model that an older version does not know would stop every fan loading
        # after a downgrade.
        if "pulsar" in name.lower():
            return DeviceModel.SVARA
        return None

    """##################################################
    ##################### ADD DEVICE ####################
    ##################################################"""

    async def async_step_add_device(self, user_input=None):
        """Handler for adding discovered device."""
        errors = {}

        if (
            user_input is None
            and self.device_data.get(CONF_MODEL) == DeviceModel.LEVANTE
        ):
            # Levante exposes its PIN via a readable GATT characteristic
            # after a reboot. So we can try to auto-discover the PIN.
            try:
                fan = BaseDevice(self.hass, self.device_data[CONF_MAC], 0)
                if await fan.connect():
                    try:
                        pin = await fan.getAuth()
                    finally:
                        await fan.disconnect()
                    if pin != 0:
                        self.device_data[CONF_PIN] = str(pin)
            except Exception:
                _LOGGER.warning("Failed to auto-discover PIN for %s", self.device_data[CONF_MAC], exc_info=True)

        if user_input is not None:
            dev_mac = dr.format_mac(user_input[CONF_MAC])
            if self.device_exists(dev_mac):
                return self.async_abort(
                    reason="device_already_configured",
                    description_placeholders={"dev_name": dev_mac},
                )

            pin = clean_pin(user_input[CONF_PIN])
            if pin is None:
                errors[CONF_PIN] = "invalid_pin"
                self.device_data = user_input
            elif (pin_ok := await check_pin(self.hass, dev_mac, pin)) is not None:
                user_input = {**user_input, CONF_PIN: pin}
                if pin_ok or self.accept_wrong_pin:
                    device_cfg = dict(user_input)
                    device_cfg[CONF_MAC] = dev_mac

                    """Make sure integration is installed"""
                    self.config_entry = self.get_pax_config_entry(CONFIG_ENTRY_NAME)
                    if self.config_entry is None:
                        # No integration installed, add entry with new device
                        await self.async_set_unique_id(CONFIG_ENTRY_NAME)
                        new_data = {CONF_DEVICES: {}}
                        new_data[CONF_DEVICES][dev_mac] = device_cfg
                        _LOGGER.debug("Creating config entry for %s", dev_mac)

                        return self.async_create_entry(
                            title=CONFIG_ENTRY_NAME,
                            data=new_data,
                            description_placeholders={
                                "dev_name": new_data[CONF_DEVICES][dev_mac][CONF_NAME]
                            },
                        )
                    else:
                        # Integration found, update with new device
                        new_data = dict(self.config_entry.data)
                        new_data[CONF_DEVICES] = {
                            mac: dict(cfg)
                            for mac, cfg in new_data[CONF_DEVICES].items()
                        }
                        new_data[CONF_DEVICES][dev_mac] = device_cfg

                        self.hass.config_entries.async_update_entry(
                            self.config_entry, data=new_data
                        )

                        return self.async_abort(
                            reason="add_success",
                            description_placeholders={
                                "dev_name": user_input[CONF_NAME]
                            },
                        )
                else:
                    # Store values for accept / decline wrong pin
                    self.device_data = user_input
                    errors["base"] = "wrong_pin"
                    return await self.async_step_wrong_pin()
            else:
                errors["base"] = "cannot_connect"
                # Store values for new attempt
                self.device_data = user_input

        data_schema = getDeviceSchemaAdd(self.device_data)
        return self.async_show_form(
            step_id="add_device", data_schema=data_schema, errors=errors
        )

    """##################################################
    ###################### WRONG PIN ####################
    ##################################################"""

    async def async_step_wrong_pin(self, user_input=None):
        """Accept or decline wrong pin."""
        errors = {}

        if user_input is not None:
            if user_input.get(CONF_WRONG_PIN_SELECTOR) == "accept":
                self.accept_wrong_pin = True
                return await self.async_step_add_device(self.device_data)
            if user_input.get(CONF_WRONG_PIN_SELECTOR) == "decline":
                self.accept_wrong_pin = False
                return await self.async_step_add_device()
            if user_input.get(CONF_WRONG_PIN_SELECTOR) == "pair":
                # Use the helper function
                result, error = await attempt_pair_device(self.hass, self.device_data)
                if result:
                    self.accept_wrong_pin = False
                    return await self.async_step_add_device()
                errors["base"] = error

        return self.async_show_form(
            step_id="wrong_pin", data_schema=MENU_WRONG_PIN_SCHEMA, errors=errors
        )


class PaxOptionsFlowHandler(OptionsFlow):
    def __init__(self):
        self.selected_device = None  # Mac address / key
        self.device_data = DEVICE_DATA.copy()  # Data of "current" device
        self.accept_wrong_pin = False

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        # Manage the options for the custom component."""

        if user_input is not None:
            if user_input.get(CONF_ACTION) == CONF_ADD_DEVICE:
                return await self.async_step_add_device()
            if user_input.get(CONF_ACTION) == CONF_EDIT_DEVICE:
                return await self.async_step_select_edit_device()
            if user_input.get(CONF_ACTION) == CONF_REMOVE_DEVICE:
                return await self.async_step_remove_device()

        return self.async_show_form(step_id="init", data_schema=CONFIGURE_SCHEMA)

    def device_exists(self, device_key) -> bool:
        return device_in_map(
            self.config_entry.data.get(CONF_DEVICES), device_key, dr.format_mac
        )

    """##################################################
    ##################### ADD DEVICE ####################
    ##################################################"""

    async def async_step_add_device(self, user_input=None):
        """Handler for adding device."""
        errors = {}

        if user_input is not None:
            dev_mac = dr.format_mac(user_input[CONF_MAC])
            if self.device_exists(dev_mac):
                return self.async_abort(
                    reason="already_configured",
                    description_placeholders={
                        "dev_name": dev_mac,
                    },
                )

            pin = clean_pin(user_input[CONF_PIN])
            if pin is None:
                errors[CONF_PIN] = "invalid_pin"
                self.device_data = user_input
            elif (pin_ok := await check_pin(self.hass, dev_mac, pin)) is not None:
                user_input = {**user_input, CONF_PIN: pin}
                if pin_ok or self.accept_wrong_pin:
                    device_cfg = dict(user_input)
                    device_cfg[CONF_MAC] = dev_mac

                    # Add device to config entry
                    new_data = dict(self.config_entry.data)
                    new_data[CONF_DEVICES] = {
                        mac: dict(cfg)
                        for mac, cfg in new_data[CONF_DEVICES].items()
                    }
                    new_data[CONF_DEVICES][dev_mac] = device_cfg

                    self.hass.config_entries.async_update_entry(
                        self.config_entry, data=new_data
                    )

                    return self.async_abort(
                        reason="add_success",
                        description_placeholders={
                            "dev_name": new_data[CONF_DEVICES][dev_mac][CONF_NAME],
                        },
                    )
                else:
                    # Store values for accept / decline wrong pin
                    self.device_data = user_input
                    errors["base"] = "wrong_pin"
                    return await self.async_step_wrong_pin()
            else:
                errors["base"] = "cannot_connect"
                # Store values for new attempt
                self.device_data = user_input

        data_schema = getDeviceSchemaAdd(self.device_data)
        return self.async_show_form(
            step_id="add_device", data_schema=data_schema, errors=errors
        )

    """##################################################
    ###################### WRONG PIN ####################
    ##################################################"""

    async def async_step_wrong_pin(self, user_input=None):
        """Accept or decline wrong pin."""
        errors = {}

        if user_input is not None:
            if user_input.get(CONF_WRONG_PIN_SELECTOR) == "accept":
                self.accept_wrong_pin = True
                return await self.async_step_add_device(self.device_data)
            if user_input.get(CONF_WRONG_PIN_SELECTOR) == "decline":
                self.accept_wrong_pin = False
                return await self.async_step_add_device()
            if user_input.get(CONF_WRONG_PIN_SELECTOR) == "pair":
                # Use the helper function
                result, error = await attempt_pair_device(self.hass, self.device_data)
                if result:
                    self.accept_wrong_pin = False
                    return await self.async_step_add_device()
                errors["base"] = error

        return self.async_show_form(
            step_id="wrong_pin", data_schema=MENU_WRONG_PIN_SCHEMA, errors=errors
        )

    """##################################################
    ################# SELECT EDIT DEVICE ################
    ##################################################"""

    async def async_step_select_edit_device(self, user_input=None):
        """Handler for selecting device to edit."""
        errors = {}

        if user_input is not None:
            self.selected_device = user_input[SELECTED_DEVICE]
            self.device_data = self.config_entry.data[CONF_DEVICES][
                self.selected_device
            ]

            return await self.async_step_edit_device()

        devices = {}
        for dev_id, dev_config in self.config_entry.data[CONF_DEVICES].items():
            devices[dev_id] = dev_config[CONF_NAME]

        return self.async_show_form(
            step_id="select_edit_device",
            data_schema=getDeviceSchemaSelect(devices),
            errors=errors,
        )

    """##################################################
    #################### EDIT DEVICE ###################
    ##################################################"""

    async def async_step_edit_device(self, user_input=None):
        """Handler for inputting new data for device."""
        errors = {}

        if user_input is not None:
            # Update device in config entry.
            #
            # .copy() is shallow, so new_data[CONF_DEVICES] would be the same
            # dict object as config_entry.data[CONF_DEVICES]; updating it in
            # place mutates the live entry, async_update_entry() then compares
            # the entry against itself, finds no change, and skips both the
            # save and the update listener that reloads the entry.
            pin = clean_pin(user_input[CONF_PIN])
            if pin is None:
                errors[CONF_PIN] = "invalid_pin"
                self.device_data = {**self.device_data, **user_input}
            else:
                new_data = dict(self.config_entry.data)
                new_data[CONF_DEVICES] = {
                    mac: dict(cfg) for mac, cfg in new_data[CONF_DEVICES].items()
                }
                new_data[CONF_DEVICES][self.selected_device].update(
                    {**user_input, CONF_PIN: pin}
                )
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data=new_data
                )

                return self.async_abort(
                    reason="edit_success",
                    description_placeholders={
                        "dev_name": new_data[CONF_DEVICES][self.selected_device][
                            CONF_NAME
                        ]
                    },
                )

        return self.async_show_form(
            step_id="edit_device",
            data_schema=getDeviceSchemaEdit(self.device_data),
            errors=errors,
            description_placeholders={
                "dev_name": self.config_entry.data[CONF_DEVICES][self.selected_device][
                    CONF_NAME
                ]
            },
        )

    """##################################################
    #################### REMOVE DEVICE ##################
    ##################################################"""

    async def async_step_remove_device(self, user_input=None):
        """Handler for selecting device to remove."""
        errors = {}

        if user_input is not None:
            self.selected_device = user_input[SELECTED_DEVICE]
            self.device_data = self.config_entry.data[CONF_DEVICES][
                self.selected_device
            ]

            # Remove device from config entry
            new_data = dict(self.config_entry.data)
            new_data[CONF_DEVICES] = {
                mac: dict(cfg)
                for mac, cfg in new_data[CONF_DEVICES].items()
            }
            new_data[CONF_DEVICES].pop(self.selected_device)

            await self.async_remove_device(
                self.config_entry.entry_id, self.selected_device
            )
            self.hass.config_entries.async_update_entry(
                self.config_entry, data=new_data
            )

            return self.async_abort(
                reason="remove_success",
                description_placeholders={"dev_name": self.device_data[CONF_NAME]},
            )

        devices = {}
        for dev_id, dev_config in self.config_entry.data[CONF_DEVICES].items():
            devices[dev_id] = dev_config[CONF_NAME]

        return self.async_show_form(
            step_id="remove_device",
            data_schema=getDeviceSchemaSelect(devices),
            errors=errors,
        )

    async def async_remove_device(self, entry_id, mac) -> None:
        """Remove device"""
        device_id = None
        dev_reg = dr.async_get(self.hass)
        # Workaround for Home Assistant before 2026.8. async_get_device() is
        # deprecated and stops working in 2027.8. Its replacement,
        # async_get_device_by_identifier((DOMAIN, mac), entry_id), does not exist
        # before 2026.8. Use that when hacs.json requires 2026.8 or later.
        # https://developers.home-assistant.io/blog/2026/07/21/device-registry-single-config-entry/
        # https://github.com/eriknn/ha-pax_ble/issues/169
        dev_entry = next(
            (
                device
                for device in dr.async_entries_for_config_entry(dev_reg, entry_id)
                if (DOMAIN, mac) in device.identifiers
            ),
            None,
        )
        if dev_entry is not None:
            device_id = dev_entry.id
            dev_reg.async_remove_device(device_id)

        """Remove entities"""
        ent_reg = er.async_get(self.hass)
        reg_entities = {}
        for ent in er.async_entries_for_config_entry(ent_reg, entry_id):
            if device_id == ent.device_id:
                reg_entities[ent.unique_id] = ent.entity_id
        for entity_id in reg_entities.values():
            ent_reg.async_remove(entity_id)


""" ################################################### """
"""                      Static schemas                 """
""" ################################################ """

CONF_ACTIONS = [CONF_ADD_DEVICE, CONF_EDIT_DEVICE, CONF_REMOVE_DEVICE]
CONFIGURE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ACTION): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=CONF_ACTIONS, translation_key=CONF_ACTION
            ),
        )
    }
)

""" ################################################### """
"""                     Dynamic schemas                 """
""" ################################################### """


# Schema taking device details when adding
def getDeviceSchemaAdd(user_input: dict[str, Any] | None = None) -> vol.Schema:
    DEVICE_MODELS = list(DeviceModel)

    data_schema = vol.Schema(
        {
            vol.Required(
                CONF_NAME, description="Name", default=user_input[CONF_NAME]
            ): cv.string,
            vol.Required(
                CONF_MODEL, description="Model", default=user_input[CONF_MODEL]
            ): vol.In(DEVICE_MODELS),
            vol.Required(
                CONF_MAC, description="MAC Address", default=user_input[CONF_MAC]
            ): cv.string,
            vol.Required(
                CONF_PIN, description="Pin Code", default=user_input[CONF_PIN]
            ): cv.string,
            vol.Optional(
                CONF_SCAN_INTERVAL, default=user_input[CONF_SCAN_INTERVAL]
            ): vol.All(vol.Coerce(int), vol.Range(min=5, max=999)),
            vol.Optional(
                CONF_SCAN_INTERVAL_FAST, default=user_input[CONF_SCAN_INTERVAL_FAST]
            ): vol.All(vol.Coerce(int), vol.Range(min=5, max=999)),
        }
    )

    return data_schema


# Schema taking device details when editing
def getDeviceSchemaEdit(user_input: dict[str, Any] | None = None) -> vol.Schema:
    data_schema = vol.Schema(
        {
            vol.Required(
                CONF_PIN, description="Pin Code", default=user_input[CONF_PIN]
            ): cv.string,
            vol.Optional(
                CONF_SCAN_INTERVAL, default=user_input[CONF_SCAN_INTERVAL]
            ): vol.All(vol.Coerce(int), vol.Range(min=5, max=999)),
            vol.Optional(
                CONF_SCAN_INTERVAL_FAST, default=user_input[CONF_SCAN_INTERVAL_FAST]
            ): vol.All(vol.Coerce(int), vol.Range(min=5, max=999)),
        }
    )

    return data_schema


# Schema for selecting device to edit
def getDeviceSchemaSelect(devices: dict[str, Any] | None = None) -> vol.Schema:
    schema_devices = {}
    for dev_key, dev_name in devices.items():
        schema_devices[dev_key] = f"{dev_name} ({dev_key})"

    data_schema = vol.Schema({vol.Required(SELECTED_DEVICE): vol.In(schema_devices)})

    return data_schema


# Schema for accepting wrong pin
MENU_WRONG_PIN_VALUES = ["accept", "decline", "pair"]
MENU_WRONG_PIN_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_WRONG_PIN_SELECTOR): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=MENU_WRONG_PIN_VALUES, translation_key=CONF_WRONG_PIN_SELECTOR
            ),
        )
    }
)

""" ################################################### """
"""                     Helper functions                """
""" ################################################### """


async def attempt_pair_device(hass, device_data):
    """Helper method to attempt pairing a device."""
    device = SimpleNamespace(name="Config Flow Device")
    coordinator = getCoordinator(hass, device_data, device)

    if await coordinator._fan.connect():
        try:
            result = await coordinator._fan.pair()
            device_data[CONF_PIN] = result
            return True, None
        except Exception as e:
            _LOGGER.error(f"Error during pairing: {e}")
            return False, "cannot_pair"
        finally:
            await coordinator._fan.disconnect()
    else:
        return False, "cannot_connect"
