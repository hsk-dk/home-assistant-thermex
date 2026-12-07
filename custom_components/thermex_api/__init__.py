# File: __init__.py
"""Thermex API integration."""
import logging
from datetime import datetime, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.components.fan import DOMAIN as FAN_DOMAIN
from homeassistant.const import CONF_DEVICE_ID, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import service
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .const import (
    DOMAIN,
    MAX_DELAYED_OFF_MINUTES,
    MIN_DELAYED_OFF_MINUTES,
    RUNTIME_CHECKPOINT_INTERVAL,
    RUNTIME_STORAGE_FILE,
    STARTUP,
    STORAGE_VERSION,
)
from .coordinator import ThermexCoordinator
from .data import ThermexConfigEntry, ThermexData
from .hub import ThermexAuthError, ThermexHub
from .repairs import OfflineIssue, async_stop_watching, async_watch_unreachable
from .runtime_manager import RuntimeManager

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["light", "fan", "sensor", "binary_sensor", "button"]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# action name -> (method on the fan entity, schema of the action's own fields)
FAN_ACTIONS: dict[str, tuple[str, dict[Any, Any] | None]] = {
    "reset_runtime": ("async_reset", None),
    "start_delayed_off": ("start_delayed_off", {
        vol.Optional("minutes"): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_DELAYED_OFF_MINUTES, max=MAX_DELAYED_OFF_MINUTES)
        ),
    }),
    "cancel_delayed_off": ("cancel_delayed_off", None),
}


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions once, so they exist even before an entry is loaded."""
    for name, (method, schema) in FAN_ACTIONS.items():
        service.async_register_platform_entity_service(
            hass,
            DOMAIN,
            name,
            entity_domain=FAN_DOMAIN,
            schema=schema,
            func=method,
        )
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ThermexConfigEntry) -> bool:
    """Migrate old config entries.

    v1 -> v2: the ids of the device and all entities were derived from the host.
    Freeze that id into the entry so a later IP change no longer creates a new
    device and entities (nothing in the registries has to change), and stop using
    the IP address as the config entry's unique id.
    """
    if entry.version > 2:
        return False  # written by a newer version: do not guess its format
    if entry.version == 1:
        device_id = f"thermex_{entry.data['host'].replace('.', '_')}"
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_DEVICE_ID: device_id},
            unique_id=device_id,
            version=2,
        )
        _LOGGER.debug("Migrated Thermex entry %s to version 2", entry.entry_id)
    return True


def _runtime_store(hass: HomeAssistant, entry: ThermexConfigEntry) -> Store[dict[str, Any]]:
    """Where the filter time of one entry is kept."""
    return Store(hass, STORAGE_VERSION, RUNTIME_STORAGE_FILE.format(entry_id=entry.entry_id))


async def async_setup_entry(hass: HomeAssistant, entry: ThermexConfigEntry) -> bool:
    """Set up Thermex API from a config entry."""
    integration = await async_get_integration(hass, DOMAIN)
    _LOGGER.info(STARTUP, integration.version)

    host = entry.data["host"]
    api_key = entry.data["api_key"]

    # 1) Create and connect the Hub
    hub = ThermexHub(hass, host, api_key, entry.entry_id, entry.data.get(CONF_DEVICE_ID))
    try:
        await hub.connect()
    except ThermexAuthError as err:
        async_stop_watching(hass, entry.entry_id)  # it is there: reauthentication takes over
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="invalid_auth",
            translation_placeholders={"host": host},
        ) from err
    except Exception as err:
        async_watch_unreachable(hass, entry, host)
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"host": host},
        ) from err

    # If the hood later rejects the password (e.g. it was changed), start reauth
    hub.on_auth_failure = lambda: entry.async_start_reauth(hass)

    # Anything below can fail; never leave the websocket open if setup aborts
    try:
        # 2) Initialize & load the shared RuntimeManager
        runtime_manager = RuntimeManager(_runtime_store(hass, entry))
        await runtime_manager.load()

        # 3) The coordinator holds the hood's state; the first refresh fetches it
        coordinator = ThermexCoordinator(hass, entry, hub, runtime_manager)
        await coordinator.async_config_entry_first_refresh()
        coordinator.delayed_off.restore()
        async_stop_watching(hass, entry.entry_id)
        OfflineIssue(hass, entry, hub).start()

        # 4) Share everything with the platforms
        entry.runtime_data = ThermexData(
            hub=hub, runtime_manager=runtime_manager, coordinator=coordinator
        )

        # While the fan runs, regularly move the open session into the saved total
        async def _checkpoint(_now: datetime) -> None:
            if runtime_manager.is_running():
                runtime_manager.checkpoint()
                await runtime_manager.save()

        entry.async_on_unload(
            async_track_time_interval(
                hass, _checkpoint, timedelta(seconds=RUNTIME_CHECKPOINT_INTERVAL)
            )
        )

        # Home Assistant does not unload entries when it stops: save the open session
        # here, or up to one checkpoint interval of running time is lost on a restart.
        async def _save_on_stop(_event: Event) -> None:
            runtime_manager.checkpoint()
            await runtime_manager.save()

        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _save_on_stop)
        )

        # 5) Forward setup to all platforms (the options flow reloads the entry itself)
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except ConfigEntryNotReady:
        async_watch_unreachable(hass, entry, host)  # logged in, but no state
        await hub.close()
        raise
    except BaseException:
        await hub.close()
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ThermexConfigEntry) -> bool:
    """Unload a config entry and clean up the hub."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        # Close the open session so a reload does not lose the time the fan has
        # been running since it started (a new session begins with the first status
        # after the reload). Home Assistant stopping is handled by `_save_on_stop`.
        runtime_manager = entry.runtime_data.runtime_manager
        runtime_manager.stop()
        await runtime_manager.save()
        await entry.runtime_data.hub.close()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ThermexConfigEntry) -> None:
    """Clean up after a deleted entry.

    The stored filter time is named after the entry id, which a re-added hood does not
    get back, so the file would only be left behind.
    """
    async_stop_watching(hass, entry.entry_id)
    await _runtime_store(hass, entry).async_remove()
