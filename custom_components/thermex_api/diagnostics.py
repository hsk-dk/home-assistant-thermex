"""Diagnostics support for Thermex integration."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .data import ThermexConfigEntry

TO_REDACT = {"host", "api_key", "unique_id", "mac", "device_id"}


def _scrub(value: Any, host: str) -> Any:
    """Remove the hood's address from texts (errors and messages mention it)."""
    if isinstance(value, str):
        return value.replace(host, "**REDACTED**") if host else value
    if isinstance(value, dict):
        return {key: _scrub(item, host) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub(item, host) for item in value]
    return value


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ThermexConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry (never the API password)."""
    host = entry.data.get("host", "")
    setup = {
        "version": f"{entry.version}.{entry.minor_version}",
        "data": dict(entry.data),
        "options": dict(entry.options),
    }
    data = getattr(entry, "runtime_data", None)
    if data is None:
        # Not loaded, typically because the hood cannot be reached: that is when a
        # download is wanted the most, so report why instead of failing
        not_loaded = {
            "entry_state": entry.state.value,
            "reason": entry.reason,
            **setup,
        }
        return async_redact_data(_scrub(not_loaded, host), TO_REDACT)
    runtime_manager = data.runtime_manager
    state = data.coordinator.data

    diagnostics = {
        **setup,
        **data.hub.diagnostics(),
        "state": asdict(state) if state else None,
        "runtime_data": {
            "runtime_hours": runtime_manager.get_runtime_hours(),
            "last_reset": runtime_manager.get_last_reset(),
            "days_since_reset": runtime_manager.get_days_since_reset(),
        },
    }
    return async_redact_data(_scrub(diagnostics, host), TO_REDACT)
