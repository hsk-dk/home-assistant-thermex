"""Config and options flow for Thermex API."""
import asyncio
import ipaddress
import logging
import re
import socket
import uuid
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigFlowResult
from homeassistant.const import CONF_DEVICE_ID, CONF_HOST, CONF_MAC, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo

from .const import (
    DEFAULT_ALERT_DAYS,
    DEFAULT_ALERT_HOURS,
    DEFAULT_DELAYED_OFF_MINUTES,
    DOMAIN,
    MAX_DELAYED_OFF_MINUTES,
    MIN_DELAYED_OFF_MINUTES,
)
from .hub import ThermexAuthError, ThermexHub

_LOGGER = logging.getLogger(__name__)

# How long the connection in use gets to prove that the hood is still there
_PROBE_TIMEOUT = 5

_HOSTNAME = re.compile(
    r"^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


def _resolve(host: str) -> set[str]:
    """The IPv4 addresses of a host name; none if it cannot be looked up."""
    try:
        found = socket.getaddrinfo(host, None, family=socket.AF_INET)
    except (OSError, UnicodeError):
        return set()
    return {str(info[4][0]) for info in found}


def _clean_host(value: str) -> str | None:
    """The trimmed address, or None if it is not an IPv4 address or a host name.

    Nothing that could change the URL built from it gets through. This is checked in
    the steps, not in the schema: Home Assistant cannot turn a function of our own
    into a form field, and answers with an error instead of the form.
    """
    host = value.strip()
    if not host or len(host) > 253 or not _HOSTNAME.match(host):
        return None
    return host


# The password is entered as a password: not readable on screen, not offered to autofill
PASSWORD_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

# An empty password keeps the stored one: a new IP address should not need it again
STEP_RECONFIGURE_DATA_SCHEMA = vol.Schema({
    vol.Required("host"): str,
    vol.Optional("api_key"): PASSWORD_SELECTOR,
})
# Not every model has the Decolight, so it is asked for when the hood is added
# (the same option can be changed later under Configure).
STEP_USER_DATA_SCHEMA = vol.Schema({
    vol.Required("host"): str,
    vol.Required("api_key"): PASSWORD_SELECTOR,
    vol.Optional("enable_decolight", default=False): bool,
})
STEP_DISCOVERY_DATA_SCHEMA = vol.Schema({
    vol.Required("api_key"): PASSWORD_SELECTOR,
    vol.Optional("enable_decolight", default=False): bool,
})

async def _async_validate_connection(hass: HomeAssistant, host: str, api_key: str) -> str | None:
    """Try to connect; return an error key (or None on success)."""
    hub = ThermexHub(hass, host, api_key, "config_flow")
    try:
        await hub.connect()
    except ThermexAuthError:
        return "invalid_auth"
    except Exception as err:
        _LOGGER.debug("Unable to connect to Thermex: %s", err)
        return "cannot_connect"
    finally:
        # Always close the temporary hub to prevent resource leaks
        try:
            await hub.close()
        except Exception as err:
            _LOGGER.debug("Error closing temporary hub: %s", err)
    return None


def _typed_values(user_input: Mapping[str, Any], error: str) -> dict[str, Any]:
    """What to fill back into a form that is shown again after an error.

    Only what was just typed, never a stored password; a password the hood rejected
    is left out.
    """
    return {
        key: value
        for key, value in user_input.items()
        if not (key == "api_key" and error == "invalid_auth")
    }


async def _async_still_answers(entry: ConfigEntry) -> bool:
    """Whether the hood answers on the connection in use right now.

    The connection can look open for a minute or two after the hood lost power, so
    it is asked instead of trusted.
    """
    hub = getattr(getattr(entry, "runtime_data", None), "hub", None)
    if entry.state is not ConfigEntryState.LOADED or hub is None or not hub.available:
        return False
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT):
            await hub.send_request("status", {}, resend_if_lost=False)
    except (ConnectionError, TimeoutError):
        return False
    return True


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Thermex API."""
    VERSION = 2

    async def _async_is_address(self, stored: str | None, ip: str) -> bool:
        """Whether the stored address, which may be a host name, is this IP address."""
        if not stored:
            return False
        if stored == ip:
            return True
        try:
            ipaddress.ip_address(stored)
        except ValueError:
            return ip in await self.hass.async_add_executor_job(_resolve, stored)
        return False

    def __init__(self) -> None:
        self._discovered_host: str | None = None
        self._discovered_mac: str | None = None
        self._moved_entry_id: str | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="user", data_schema=STEP_USER_DATA_SCHEMA
            )

        host = _clean_host(user_input["host"])
        if host is None:
            return self.async_show_form(
                step_id="user",
                data_schema=self.add_suggested_values_to_schema(
                    STEP_USER_DATA_SCHEMA, _typed_values(user_input, "invalid_host")
                ),
                errors={"host": "invalid_host"},
            )

        # One config entry per hood. The hood has no serial/MAC we can read, so
        # duplicates are detected by address, and a generated id (not the IP)
        # identifies the device and its entities from now on.
        self._async_abort_entries_match({CONF_HOST: host})
        device_id = f"thermex_{uuid.uuid4().hex[:12]}"
        await self.async_set_unique_id(device_id)

        error = await _async_validate_connection(
            self.hass, host, user_input["api_key"]
        )
        if error:
            return self.async_show_form(
                step_id="user",
                data_schema=self.add_suggested_values_to_schema(
                    STEP_USER_DATA_SCHEMA, _typed_values(user_input, error)
                ),
                errors={"base": error},
            )

        return self.async_create_entry(
            title=host,
            data={
                CONF_HOST: host,
                "api_key": user_input["api_key"],
                CONF_DEVICE_ID: device_id,
            },
            options={"enable_decolight": user_input["enable_decolight"]},
        )

    async def async_step_dhcp(self, discovery_info: DhcpServiceInfo) -> ConfigFlowResult:
        """A device named Thermex-ESP showed up on the network.

        The hood has no serial number, but its MAC address identifies it. An existing
        hood is recognised by the MAC (and learns it the first time it is seen at its
        known address). A DHCP announcement is not proof of identity, so a new address
        is only used, and the API password only sent there, once the user has confirmed.
        """
        host = discovery_info.ip
        mac = format_mac(discovery_info.macaddress)
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return self.async_abort(reason="invalid_discovery")
        if (
            address.version != 4
            or address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_unspecified
            or not address.is_private
        ):
            return self.async_abort(reason="invalid_discovery")

        for entry in self._async_current_entries(include_ignore=False):
            known_mac = entry.data.get(CONF_MAC)
            same_address = await self._async_is_address(entry.data.get(CONF_HOST), host)
            if known_mac == mac or (known_mac is None and same_address):
                if same_address:
                    return self.async_update_reload_and_abort(
                        entry,
                        # A host name that leads to this address is kept as it is
                        data_updates={CONF_MAC: mac},
                        reason="already_configured",
                        reload_even_if_entry_is_unchanged=False,
                    )
                if await _async_still_answers(entry):
                    return self.async_abort(reason="already_configured")
                # One card for each address, so that a false announcement cannot keep
                # the real one from being shown
                await self.async_set_unique_id(f"{mac}_{host}")
                self._abort_if_unique_id_configured()
                self._discovered_host = host
                self._discovered_mac = mac
                self._moved_entry_id = entry.entry_id
                self.context["title_placeholders"] = {"host": host}
                return await self.async_step_moved()

        # Also stops a second flow for the same hood, and a hood the user has ignored.
        await self.async_set_unique_id(mac)
        self._abort_if_unique_id_configured()

        self._discovered_host = host
        self._discovered_mac = mac
        self.context["title_placeholders"] = {"host": host}
        return await self.async_step_discovery_confirm()

    async def async_step_moved(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before a hood that is already set up is moved to a new address."""
        assert self._discovered_host is not None and self._moved_entry_id is not None
        entry = self.hass.config_entries.async_get_entry(self._moved_entry_id)
        if entry is None:
            return self.async_abort(reason="entry_removed")
        errors: dict[str, str] = {}

        if user_input is not None:
            if await _async_still_answers(entry):
                return self.async_abort(reason="old_address_answers")
            error = await _async_validate_connection(
                self.hass, self._discovered_host, entry.data["api_key"]
            )
            if not error:
                return self.async_update_reload_and_abort(
                    entry,
                    title=(
                        self._discovered_host
                        if entry.title == entry.data[CONF_HOST]
                        else entry.title
                    ),
                    data_updates={
                        CONF_HOST: self._discovered_host,
                        CONF_MAC: self._discovered_mac,
                    },
                    reason="address_updated",
                )
            errors["base"] = error

        self._set_confirm_only()
        return self.async_show_form(
            step_id="moved",
            data_schema=vol.Schema({}),
            description_placeholders={
                "host": self._discovered_host,
                "old_host": entry.data[CONF_HOST],
            },
            errors=errors,
        )

    async def async_step_discovery_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the API password of a discovered hood."""
        assert self._discovered_host is not None
        errors: dict[str, str] = {}
        typed: dict[str, Any] = {}

        if user_input is not None:
            # It may have been added by hand while this card was waiting
            for entry in self._async_current_entries(include_ignore=False):
                if await self._async_is_address(entry.data.get(CONF_HOST), self._discovered_host):
                    return self.async_abort(reason="already_configured")
            error = await _async_validate_connection(
                self.hass, self._discovered_host, user_input["api_key"]
            )
            if not error:
                device_id = f"thermex_{uuid.uuid4().hex[:12]}"
                await self.async_set_unique_id(device_id)
                return self.async_create_entry(
                    title=self._discovered_host,
                    data={
                        CONF_HOST: self._discovered_host,
                        "api_key": user_input["api_key"],
                        CONF_DEVICE_ID: device_id,
                        CONF_MAC: self._discovered_mac,
                    },
                    options={"enable_decolight": user_input["enable_decolight"]},
                )
            errors["base"] = error
            typed = _typed_values(user_input, error)

        return self.async_show_form(
            step_id="discovery_confirm",
            data_schema=self.add_suggested_values_to_schema(STEP_DISCOVERY_DATA_SCHEMA, typed),
            description_placeholders={"host": self._discovered_host},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the host and/or API password of an existing hood."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            host = _clean_host(user_input["host"])
            if host is None:
                errors["host"] = "invalid_host"
            elif any(
                other.entry_id != entry.entry_id and other.data.get("host") == host
                for other in self._async_current_entries()
            ):
                errors["base"] = "host_in_use"
            else:
                api_key = user_input.get("api_key") or entry.data["api_key"]
                error = await _async_validate_connection(self.hass, host, api_key)
                if error:
                    errors["base"] = error
                else:
                    new_data = {**entry.data, "host": host, "api_key": api_key}
                    # Learned again from the next announcement at this address. The old
                    # one may belong to another device, even when the address is kept
                    new_data.pop(CONF_MAC, None)
                    return self.async_update_reload_and_abort(
                        entry,
                        title=host if entry.title == entry.data["host"] else entry.title,
                        data=new_data,
                    )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_RECONFIGURE_DATA_SCHEMA,
                # The stored password is not sent back to the browser
                _typed_values(user_input, errors.get("base", ""))
                if user_input
                else {"host": entry.data["host"]},
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Start reauthentication when the hood rejects the API password."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new API password."""
        reauth_entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        typed: dict[str, Any] = {}

        if user_input is not None:
            error = await _async_validate_connection(
                self.hass, reauth_entry.data["host"], user_input["api_key"]
            )
            if error:
                errors["base"] = error
                typed = _typed_values(user_input, error)
            else:
                return self.async_update_reload_and_abort(
                    reauth_entry, data_updates={"api_key": user_input["api_key"]}
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required("api_key"): PASSWORD_SELECTOR}), typed
            ),
            description_placeholders={"host": reauth_entry.data["host"]},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> "OptionsFlowHandler":
        return OptionsFlowHandler()


def _whole_number(minimum: int, maximum: int, unit: str) -> vol.All:
    """A number box that shows its unit, kept within the range, stored as a whole number."""
    return vol.All(
        NumberSelector(
            NumberSelectorConfig(
                min=minimum,
                max=maximum,
                step=1,
                unit_of_measurement=unit,
                mode=NumberSelectorMode.BOX,
            )
        ),
        vol.Coerce(int),
    )


OPTIONS_SCHEMA = vol.Schema({
    vol.Optional("enable_decolight", default=False): bool,
    vol.Optional("fan_alert_hours", default=DEFAULT_ALERT_HOURS): _whole_number(
        1, 1000, UnitOfTime.HOURS
    ),
    vol.Optional("fan_alert_days", default=DEFAULT_ALERT_DAYS): _whole_number(
        1, 365, UnitOfTime.DAYS
    ),
    vol.Optional("fan_auto_off_delay", default=DEFAULT_DELAYED_OFF_MINUTES): _whole_number(
        MIN_DELAYED_OFF_MINUTES, MAX_DELAYED_OFF_MINUTES, UnitOfTime.MINUTES
    ),
})


class OptionsFlowHandler(config_entries.OptionsFlowWithReload):
    """Options; Home Assistant reloads the entry when they change."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage options for Thermex integration."""
        if user_input is not None:
            return self.async_create_entry(title="Options", data=user_input)

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                OPTIONS_SCHEMA, self.config_entry.options
            ),
        )
