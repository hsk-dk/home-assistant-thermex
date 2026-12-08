# File: binary_sensor.py
"""
Thermex API binary sensor for the grease filter cleaning notice.
"""
import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .coordinator import ThermexCoordinator
from .data import ThermexConfigEntry
from .entity import ThermexEntity
from .runtime_manager import evaluate_filter_alert

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: ThermexConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Set up the Thermex filter-alert binary sensor."""
    async_add_entities([ThermexFilterAlert(entry.runtime_data.coordinator)])


class ThermexFilterAlert(ThermexEntity, BinarySensorEntity):
    """Goes ON when the runtime or the time since the last cleaning exceeds its threshold."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "thermex_binary_sensor_threshold_alert"
    _requires_connection = False  # computed from locally stored runtime
    # These change while the fan runs: keep them in the state but out of the recorder
    _unrecorded_attributes = frozenset({"runtime_hours", "days_since_reset"})

    def __init__(self, coordinator: ThermexCoordinator):
        super().__init__(coordinator)
        self._runtime_manager = coordinator.runtime_manager
        self._attr_unique_id = f"{self._hub.unique_id}_threshold_alert"

    async def async_added_to_hass(self) -> None:
        """The days run out with the calendar, also while the hood sends nothing."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_time_interval(self.hass, self._hourly, timedelta(hours=1))
        )

    @callback
    def _hourly(self, _now: datetime) -> None:
        self.async_write_ha_state()

    def _evaluate(self) -> dict[str, Any]:
        """Compare the runtime and the age of the filter with the thresholds."""
        return evaluate_filter_alert(self._runtime_manager, self.coordinator.config_entry.options)

    @property
    def is_on(self) -> bool:
        """Return True if filter alert should be triggered."""
        result = self._evaluate()
        return bool(result["hours_exceeded"] or result["days_exceeded"])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the thresholds and which of them is exceeded."""
        return self._evaluate()
