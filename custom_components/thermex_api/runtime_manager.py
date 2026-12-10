# custom_components/thermex_api/runtime_manager.py
import logging
from collections.abc import Mapping
from datetime import datetime
from time import monotonic
from typing import Any

from homeassistant.helpers.storage import Store
from homeassistant.util.dt import parse_datetime, utcnow

from .const import (
    DEFAULT_ALERT_DAYS,
    DEFAULT_ALERT_HOURS,
    MINIMUM_RUNTIME_FOR_NO_RESET_ALERT,
    RUNTIME_SAVE_DELAY,
)

_LOGGER = logging.getLogger(__name__)


def evaluate_filter_alert(
    runtime_manager: "RuntimeManager", options: Mapping[str, Any]
) -> dict[str, Any]:
    """Compare the runtime and the age of the filter with the thresholds.

    Shared by the binary sensor and the fan's attributes, so they never disagree.
    """
    runtime_hours = runtime_manager.get_runtime_hours()
    days_since_reset = runtime_manager.get_days_since_reset()
    hours_threshold = options.get("fan_alert_hours", DEFAULT_ALERT_HOURS)
    days_threshold = options.get("fan_alert_days", DEFAULT_ALERT_DAYS)

    if days_since_reset is not None:
        days_exceeded = days_since_reset >= days_threshold
    else:
        # No reset date recorded: only alert after some real use, so a new
        # installation without any usage does not raise a false alarm
        days_exceeded = runtime_hours > MINIMUM_RUNTIME_FOR_NO_RESET_ALERT

    return {
        "runtime_hours": runtime_hours,
        "days_since_reset": days_since_reset,
        "hours_threshold": hours_threshold,
        "days_threshold": days_threshold,
        "hours_exceeded": runtime_hours >= hours_threshold,
        "days_exceeded": days_exceeded,
        "last_reset": runtime_manager.get_last_reset(),
    }

class RuntimeManager:
    """Manages persistent runtime tracking for the Thermex fan."""
    
    def __init__(self, store: Store[dict[str, Any]]) -> None:
        self._store = store
        self._data: dict[str, Any] = {}

    async def load(self) -> None:
        """Load runtime data from storage with validation.

        An error from reading the file is passed on: carrying on with empty data
        would overwrite the stored filter time with the next save.
        """
        data = await self._store.async_load()
        try:
            if data is None:
                self._data = {}
                _LOGGER.debug("No existing runtime data found, starting fresh")
                return
            
            # Validate that loaded data is a dictionary
            if not isinstance(data, dict):
                _LOGGER.warning(
                    "Corrupted runtime data (not a dict): %s. Starting fresh.",
                    type(data).__name__
                )
                self._data = {}
                return
            
            # Validate and sanitize data types
            validated_data: dict[str, Any] = {}
            
            # Validate runtime_hours (should be float >= 0)
            runtime_hours = data.get("runtime_hours")
            if runtime_hours is not None:
                try:
                    runtime_hours = float(runtime_hours)
                    if runtime_hours >= 0:
                        validated_data["runtime_hours"] = runtime_hours
                    else:
                        _LOGGER.warning("Invalid runtime_hours (negative), resetting to 0")
                        validated_data["runtime_hours"] = 0.0
                except (ValueError, TypeError):
                    _LOGGER.warning("Invalid runtime_hours type, resetting to 0")
                    validated_data["runtime_hours"] = 0.0
            
            # last_start is deliberately NOT restored: a session that was open when
            # HA stopped would otherwise count all the downtime as fan runtime.
            # If the fan is still running, the first status notify starts a new session.
            
            # Validate last_reset (should be ISO format string or None)
            last_reset = data.get("last_reset")
            if last_reset is not None and isinstance(last_reset, str):
                validated_data["last_reset"] = last_reset
            elif last_reset is not None:
                _LOGGER.warning("Invalid last_reset format, ignoring")
            
            # Validate last_preset (should be string or None)
            last_preset = data.get("last_preset")
            if last_preset is not None and isinstance(last_preset, str):
                validated_data["last_preset"] = last_preset
            elif last_preset is not None:
                _LOGGER.warning("Invalid last_preset format, ignoring")
            
            # Pending delayed turn-off (ISO timestamp) so it survives a reload/restart
            delayed_off = data.get("delayed_off_at")
            if isinstance(delayed_off, str) and parse_datetime(delayed_off) is not None:
                validated_data["delayed_off_at"] = delayed_off
            elif delayed_off is not None:
                _LOGGER.warning("Invalid delayed_off_at, ignoring")

            minutes = data.get("delayed_off_minutes")
            if isinstance(minutes, int) and minutes > 0:
                validated_data["delayed_off_minutes"] = minutes

            self._data = validated_data
            _LOGGER.debug("Runtime data loaded and validated successfully")
            
        except Exception as err:
            _LOGGER.error("Failed to load runtime data: %s. Starting fresh.", err)
            self._data = {}

    async def save(self) -> None:
        """Save runtime data to persistent storage."""
        await self._store.async_save(dict(self._data))

    def schedule_save(self) -> None:
        """Save soon: for changes the hood reports, however fast they arrive.

        Home Assistant writes it when it stops, and `save()` replaces it.
        """
        self._store.async_delay_save(lambda: dict(self._data), RUNTIME_SAVE_DELAY)

    def start(self) -> None:
        """Mark the start of a runtime session.

        Measured on the monotonic clock: a clock that is corrected while the fan runs
        (a host without a battery-backed clock) must not count as running time.
        """
        self._data["last_start"] = monotonic()

    def stop(self) -> None:
        """Mark the end of a runtime session and update total hours."""
        last_start = self._data.get("last_start")
        if last_start:
            run = max(0.0, monotonic() - last_start)
            self._data["runtime_hours"] = self._data.get("runtime_hours", 0.0) + run / 3600.0
            self._data["last_start"] = None

    def is_running(self) -> bool:
        """Whether a runtime session is currently open."""
        return bool(self._data.get("last_start"))

    def checkpoint(self) -> None:
        """Move the time of the open session into the total and keep the session open.

        Called regularly while the fan runs, and before shutdown, so that a restart
        or reload of Home Assistant never loses the session in progress.
        """
        last_start = self._data.get("last_start")
        if not last_start:
            return
        now = monotonic()
        run = max(0.0, now - last_start)
        self._data["runtime_hours"] = self._data.get("runtime_hours", 0.0) + run / 3600.0
        self._data["last_start"] = now

    def reset(self) -> None:
        """Reset the runtime counter to zero."""
        _LOGGER.info("Thermex filter time counter has been reset to 0.")
        self._data["runtime_hours"] = 0.0
        self._data["last_reset"] = utcnow().isoformat()
        self._data["last_start"] = None

    def mark_reset(self) -> None:
        """Record that the filter counts from now, keeping the hours and the open session."""
        self._data["last_reset"] = utcnow().isoformat()

    def get_runtime_hours(self) -> float:
        """Get total runtime hours, including current session if fan is running."""
        total_hours: float = self._data.get("runtime_hours", 0.0)
        
        # If fan is currently running, add current session time
        last_start = self._data.get("last_start")
        if last_start:
            current_session = max(0.0, monotonic() - last_start) / 3600.0
            total_hours += current_session
            
        return round(total_hours, 2)

    def get_last_reset(self) -> str | None:
        """Get the ISO timestamp of the last reset."""
        return self._data.get("last_reset")

    def get_days_since_reset(self) -> int | None:
        """Get number of days since last filter reset."""
        last_reset = self._data.get("last_reset")
        if not last_reset:
            return None
        
        try:
            # Try using HA's parse_datetime first (handles various formats)
            reset_time = parse_datetime(last_reset)
            if reset_time is None:
                # Fallback to fromisoformat for strict ISO format
                reset_time = datetime.fromisoformat(last_reset.replace("Z", "+00:00"))
            
            now = utcnow()
            days_diff = (now - reset_time).days
            return days_diff
        except (ValueError, AttributeError, TypeError) as e:
            _LOGGER.warning("Error calculating days since reset: %s", e)
            return None

    def get_filter_time(self) -> float:
        """Get filter time (alias for runtime hours)."""
        # For clarity: filter time is always runtime hours
        return self.get_runtime_hours()
    
    def get_delayed_off(self) -> datetime | None:
        """Return when the pending delayed turn-off is due, if any."""
        value = self._data.get("delayed_off_at")
        return parse_datetime(value) if value else None

    def get_delayed_off_minutes(self) -> int | None:
        """The delay the pending turn-off was started with, if known."""
        minutes: int | None = self._data.get("delayed_off_minutes")
        return minutes

    def set_delayed_off(self, when: datetime | None, minutes: int | None = None) -> None:
        """Remember (or clear) the pending delayed turn-off."""
        self._data.pop("delayed_off_minutes", None)
        if when is None:
            self._data.pop("delayed_off_at", None)
            return
        self._data["delayed_off_at"] = when.isoformat()
        if minutes is not None:
            self._data["delayed_off_minutes"] = minutes

    def get_last_preset(self) -> str:
        """Get the last preset mode used."""
        preset: str = self._data.get("last_preset", "off")
        return preset

    def set_last_preset(self, mode: str) -> None:
        """Set the last preset mode."""
        self._data["last_preset"] = mode
