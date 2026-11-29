# File: custom_components/thermex_api/button.py

import logging
import time

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import ThermexCoordinator
from .data import ThermexConfigEntry
from .entity import ThermexEntity

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 1

RESET_CONFIRM_SECONDS = 10  # window for the second press that confirms a reset


async def async_setup_entry(
    hass: HomeAssistant, entry: ThermexConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Set up the buttons for Thermex API."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities([
        ResetRuntimeButton(coordinator),
        DelayedTurnOffButton(coordinator),
        CancelDelayedOffButton(coordinator),
    ])


class ResetRuntimeButton(ThermexEntity, ButtonEntity):
    """Button that resets the fan runtime (filter usage) counter."""

    _attr_entity_category = EntityCategory.CONFIG  # maintenance of the filter counter
    _attr_translation_key = "thermex_button_reset_runtime"
    _requires_connection = False  # only resets the locally stored counter

    def __init__(self, coordinator: ThermexCoordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._hub.unique_id}_reset_runtime"
        self._armed_until: float = 0.0

    async def async_press(self) -> None:
        """Handle the button press.

        Resetting the filter time is easy to do by mistake, so the first press
        only arms the button; a second press within the window resets.
        """
        now = time.monotonic()
        if now >= self._armed_until:
            self._armed_until = now + RESET_CONFIRM_SECONDS
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="confirm_reset_runtime",
                translation_placeholders={"seconds": str(RESET_CONFIRM_SECONDS)},
            )
        self._armed_until = 0.0
        await self.coordinator.async_reset_runtime()


class DelayedTurnOffButton(ThermexEntity, ButtonEntity):
    """Button that starts delayed turn-off for the fan."""

    _attr_translation_key = "thermex_button_delayed_turn_off"

    def __init__(self, coordinator: ThermexCoordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._hub.unique_id}_delayed_turn_off"

    async def async_press(self) -> None:
        """Handle the button press: start delayed turn-off (errors reach the user)."""
        await self.coordinator.delayed_off.async_start()


class CancelDelayedOffButton(ThermexEntity, ButtonEntity):
    """Button that cancels a pending delayed turn-off, so a dashboard needs no script for it."""

    _attr_translation_key = "thermex_button_cancel_delayed_off"
    _requires_connection = False  # only the timer kept here is cancelled

    def __init__(self, coordinator: ThermexCoordinator):
        super().__init__(coordinator)
        self._attr_unique_id = f"{self._hub.unique_id}_cancel_delayed_off"

    async def async_press(self) -> None:
        """Handle the button press: cancel the timer (nothing happens if none is running)."""
        await self.coordinator.delayed_off.async_cancel()
