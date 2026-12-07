"""Repair issue: the hood has been unreachable for a long time."""
from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
)
from homeassistant.core import CALLBACK_TYPE, HassJob, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN, OFFLINE_ISSUE_DELAY

if TYPE_CHECKING:
    from .data import ThermexConfigEntry
    from .hub import ThermexHub

# entry id -> (address, stop callbacks) of a hood that setup has not been able to reach
_UNREACHABLE: HassKey[dict[str, tuple[str, list[CALLBACK_TYPE]]]] = HassKey(f"{DOMAIN}_unreachable")


def _issue_id(entry_id: str) -> str:
    return f"hood_offline_{entry_id}"


@callback
def _create_issue(hass: HomeAssistant, entry_id: str, host: str) -> None:
    ir.async_create_issue(
        hass,
        DOMAIN,
        _issue_id(entry_id),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="hood_offline",
        translation_placeholders={"host": host},
    )


@callback
def async_watch_unreachable(hass: HomeAssistant, entry: ConfigEntry, host: str) -> None:
    """Setup could not reach the hood: raise the repair issue if that lasts.

    `OfflineIssue` only exists once an entry is loaded. This watch lives outside the
    entry, so the clock keeps running while Home Assistant retries the setup.
    """
    watches = hass.data.setdefault(_UNREACHABLE, {})
    if entry.entry_id in watches:
        if watches[entry.entry_id][0] == host:
            return
        async_stop_watching(hass, entry.entry_id)  # reconfigured to another address

    @callback
    def _raise(_now: object) -> None:
        _create_issue(hass, entry.entry_id, host)

    @callback
    def _entry_changed(_change: ConfigEntryChange, changed: ConfigEntry) -> None:
        # Disabling an entry that is waiting for a retry calls nothing in the integration
        if changed.entry_id == entry.entry_id and changed.disabled_by:
            async_stop_watching(hass, entry.entry_id)

    watches[entry.entry_id] = (
        host,
        [
            async_call_later(
                hass, OFFLINE_ISSUE_DELAY, HassJob(_raise, cancel_on_shutdown=True)
            ),
            async_dispatcher_connect(hass, SIGNAL_CONFIG_ENTRY_CHANGED, _entry_changed),
        ],
    )


@callback
def async_stop_watching(hass: HomeAssistant, entry_id: str) -> None:
    """The hood was reached, or the entry is gone: forget it and remove the issue."""
    watch = hass.data.get(_UNREACHABLE, {}).pop(entry_id, None)
    if watch is None:
        return
    for stop in watch[1]:
        stop()
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry_id))


class OfflineIssue:
    """Raises a repair issue when the hood has been offline for a while, and clears it again.

    A hood that is switched off at the mains, or that is restarting, is back soon and needs
    no attention, so the issue only appears after OFFLINE_ISSUE_DELAY seconds. It tells the
    user what can be checked (power, Wi-Fi, the API setting, a new IP address) and goes away
    by itself as soon as the hood is connected again. A hood that rejected the API password is
    not reported: the reauthentication flow already asks for a new password, and the offline
    advice (power, Wi-Fi, IP address) would mislead.
    """

    def __init__(self, hass: HomeAssistant, entry: ThermexConfigEntry, hub: ThermexHub) -> None:
        self._hass = hass
        self._hub = hub
        self._entry_id = entry.entry_id
        self._issue_id = _issue_id(entry.entry_id)
        self._timer: CALLBACK_TYPE | None = None
        self._raised = False
        entry.async_on_unload(
            async_dispatcher_connect(hass, hub.availability_signal, self._handle_availability)
        )
        entry.async_on_unload(self.shutdown)

    @callback
    def start(self) -> None:
        """Look at the current state (the hood may already be offline when this is set up)."""
        self._handle_availability()

    @callback
    def _handle_availability(self) -> None:
        if self._hub.available:
            self._clear()
        elif (
            self._hub.connection_state != "closed"
            and not self._hub.auth_failed
            and self._timer is None
            and not self._raised
        ):
            self._timer = async_call_later(self._hass, OFFLINE_ISSUE_DELAY, self._raise_issue)

    @callback
    def _raise_issue(self, _now: object) -> None:
        self._timer = None
        if self._hub.available or self._hub.auth_failed:
            return
        self._raised = True
        _create_issue(self._hass, self._entry_id, self._hub.host)

    @callback
    def _clear(self) -> None:
        if self._timer is not None:
            self._timer()
            self._timer = None
        if self._raised:
            self._raised = False
            ir.async_delete_issue(self._hass, DOMAIN, self._issue_id)

    @callback
    def shutdown(self) -> None:
        """Stop watching and remove the issue (the entry is unloaded or removed)."""
        self._clear()
