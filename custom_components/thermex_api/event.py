"""How a delayed turn-off of the Thermex fan ended, for automations."""
from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import ThermexCoordinator
from .data import ThermexConfigEntry
from .delayed_off import OUTCOMES
from .entity import ThermexEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: ThermexConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([DelayedOffEvent(entry.runtime_data.coordinator)])


class DelayedOffEvent(ThermexEntity, EventEntity):
    """Fires when a delayed turn-off is finished, cancelled or given up."""

    _attr_translation_key = "thermex_event_delayed_turn_off"
    _attr_event_types = OUTCOMES
    _requires_connection = False  # a turn-off also ends while the hood is away

    def __init__(self, coordinator: ThermexCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._hub.unique_id}_delayed_off_result"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.delayed_off.async_add_outcome_listener(self._ended)
        )

    @callback
    def _ended(self, outcome: str) -> None:
        self._trigger_event(outcome)
        self.async_write_ha_state()
