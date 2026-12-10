# File: __init__.py
"""Thermex API integration."""
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    CONF_DEVICE_ID,
    CONF_MAC,
    ENTITY_MATCH_ALL,
    EVENT_HOMEASSISTANT_STOP,
)
from homeassistant.core import Event, HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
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

PLATFORMS = ["light", "fan", "sensor", "binary_sensor", "button", "event"]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

def _cannot_connect(host: str) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="cannot_connect",
        translation_placeholders={"host": host},
    )


async def _reset_runtime(coordinator: ThermexCoordinator, data: Mapping[str, Any]) -> None:
    await coordinator.async_reset_runtime()


async def _start_delayed_off(coordinator: ThermexCoordinator, data: Mapping[str, Any]) -> None:
    if not coordinator.hub.available:
        raise _cannot_connect(coordinator.hub.host)
    await coordinator.delayed_off.async_start(data.get("minutes"))


async def _cancel_delayed_off(coordinator: ThermexCoordinator, data: Mapping[str, Any]) -> None:
    await coordinator.delayed_off.async_cancel()


type ActionHandler = Callable[[ThermexCoordinator, Mapping[str, Any]], Awaitable[None]]

# action name -> (what it does with one hood, schema of the action's own fields)
FAN_ACTIONS: dict[str, tuple[ActionHandler, dict[Any, Any]]] = {
    "reset_runtime": (_reset_runtime, {}),
    "start_delayed_off": (_start_delayed_off, {
        vol.Optional("minutes"): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_DELAYED_OFF_MINUTES, max=MAX_DELAYED_OFF_MINUTES)
        ),
    }),
    "cancel_delayed_off": (_cancel_delayed_off, {}),
}


async def _targeted_entries(hass: HomeAssistant, call: ServiceCall) -> list[ThermexConfigEntry]:
    """The hoods an action is aimed at, through an entity, device, area or label."""
    if call.data.get(ATTR_ENTITY_ID) == ENTITY_MATCH_ALL:
        entries = hass.config_entries.async_loaded_entries(DOMAIN)
    else:
        entries = [
            entry
            for entry_id in await service.async_extract_config_entry_ids(call)
            if (entry := hass.config_entries.async_get_entry(entry_id))
            and entry.domain == DOMAIN
        ]
    if not entries:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="fan_entity_not_found"
        )
    return entries


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions once, so they exist even before an entry is loaded.

    Not as entity actions: Home Assistant silently skips unavailable entities, and
    resetting the filter time or cancelling a timer needs no connection to the hood.
    """

    async def _handle(call: ServiceCall) -> None:
        action = FAN_ACTIONS[call.service][0]
        for entry in await _targeted_entries(hass, call):
            if entry.state is ConfigEntryState.LOADED:
                await action(entry.runtime_data.coordinator, call.data)
            elif call.service == "reset_runtime" and entry.state is ConfigEntryState.SETUP_RETRY:
                # The hood was not there at startup, e.g. unplugged to clean the filter
                await _reset_stored_runtime(hass, entry)
            else:
                raise _cannot_connect(entry.data["host"])

    for name, (_action, fields) in FAN_ACTIONS.items():
        hass.services.async_register(
            DOMAIN, name, _handle, schema=cv.make_entity_service_schema(fields)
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


async def _reset_stored_runtime(hass: HomeAssistant, entry: ThermexConfigEntry) -> None:
    """Reset the filter time of an entry that is not loaded."""
    runtime_manager = RuntimeManager(_runtime_store(hass, entry))
    await runtime_manager.load()
    runtime_manager.reset()
    await runtime_manager.save()


def _update_known_device(hass: HomeAssistant, entry: ThermexConfigEntry, hub: ThermexHub) -> None:
    """Correct what an earlier version, or an earlier address, left on the device.

    The registry keeps what it was once told: the protocol version that was shown as
    firmware, and a MAC address that is no longer known to be the hood's.
    """
    registry = dr.async_get(hass)
    # None yet on a first setup: the entities create it
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if (DOMAIN, hub.unique_id) not in device.identifiers:
            continue
        connections = {c for c in device.connections if c[0] != dr.CONNECTION_NETWORK_MAC}
        if hub.mac:
            connections.add((dr.CONNECTION_NETWORK_MAC, hub.mac))
        registry.async_update_device(device.id, sw_version=None, new_connections=connections)


async def async_setup_entry(hass: HomeAssistant, entry: ThermexConfigEntry) -> bool:
    """Set up Thermex API from a config entry."""
    integration = await async_get_integration(hass, DOMAIN)
    _LOGGER.info(STARTUP, integration.version)

    host = entry.data["host"]
    api_key = entry.data["api_key"]

    # 1) Initialize & load the shared RuntimeManager
    runtime_manager = RuntimeManager(_runtime_store(hass, entry))
    try:
        await runtime_manager.load()
    except Exception as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="cannot_read_runtime"
        ) from err

    # 2) Create and connect the Hub
    hub = ThermexHub(hass, host, api_key, entry.entry_id, entry.data.get(CONF_DEVICE_ID))
    hub.mac = entry.data.get(CONF_MAC)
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
        # 3) The coordinator holds the hood's state; the first refresh fetches it
        coordinator = ThermexCoordinator(hass, entry, hub, runtime_manager)
        await coordinator.async_config_entry_first_refresh()
        coordinator.delayed_off.restore()
        async_stop_watching(hass, entry.entry_id)
        OfflineIssue(hass, entry, hub).start()

        _update_known_device(hass, entry, hub)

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
        # Then close the connection ourselves, or Home Assistant closing its web session
        # is logged as a lost hood.
        async def _on_stop(_event: Event) -> None:
            runtime_manager.checkpoint()
            await runtime_manager.save()
            await hub.close(silent=True)

        entry.async_on_unload(
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop)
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
        # Close before saving: a message that still arrives would schedule a write,
        # which could bring the file back after the entry has been removed
        await entry.runtime_data.hub.close()
        runtime_manager.stop()
        await runtime_manager.save()
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ThermexConfigEntry) -> None:
    """Clean up after a deleted entry.

    The stored filter time is named after the entry id, which a re-added hood does not
    get back, so the file would only be left behind.
    """
    async_stop_watching(hass, entry.entry_id)
    await _runtime_store(hass, entry).async_remove()
