"""The delayed turn-off of the fan: a timer that survives reloads and restarts."""
from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_DELAYED_OFF_MINUTES,
    DELAYED_OFF_CATCH_UP_MINUTES,
    DELAYED_OFF_RETRY_SECONDS,
    DELAYED_TURNOFF_COUNTDOWN_INTERVAL,
    DOMAIN,
    MAX_DELAYED_OFF_MINUTES,
    MIN_DELAYED_OFF_MINUTES,
)

if TYPE_CHECKING:
    from .hub import ThermexHub
    from .runtime_manager import RuntimeManager

_LOGGER = logging.getLogger(__name__)

_CATCH_UP = timedelta(minutes=DELAYED_OFF_CATCH_UP_MINUTES)

# How a turn-off can end
FINISHED = "finished"  # the timer turned the fan off
CANCELLED = "cancelled"  # by hand, or the fan was switched off or turned up first
FAILED = "failed"  # given up: the fan may still be running
OUTCOMES = [FINISHED, CANCELLED, FAILED]


class DelayedOffManager:
    """Turns the fan off after the configured delay.

    The due time is stored, so the timer is resumed after a reload or restart. A
    turn-off that is missed (Home Assistant was down, or the hood out of reach) is
    still carried out for a while after it was due, then dropped. Entities listen
    for changes with `async_add_listener`, and for how a turn-off ended with
    `async_add_outcome_listener`.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        options: Callable[[], Mapping[str, Any]],
        hub: ThermexHub,
        runtime_manager: RuntimeManager,
        fan_running: Callable[[], bool],
    ) -> None:
        self._hass = hass
        self._options = options
        self._hub = hub
        self._runtime_manager = runtime_manager
        self._fan_running = fan_running
        self._listeners: list[Callable[[], None]] = []
        self._off_handle: Callable[[], None] | None = None
        self._countdown_handle: Callable[[], None] | None = None
        self.active = False
        self.remaining = 0  # whole minutes left
        self.scheduled_time: datetime | None = None
        self._attempt = 0  # sending attempts made for the current turn-off
        self._generation = 0  # goes up whenever the pending turn-off is dropped
        self._shut_down = False
        self._outcome_listeners: list[Callable[[str], None]] = []
        self._unheard: str | None = None  # an outcome nobody was listening for yet
        self._sending = False  # our own "off" is on its way
        self._stopped_meanwhile = False  # ... and the fan was stopped or turned up
        self._lock = asyncio.Lock()  # a start or cancel finishes before the next one

    @property
    def delay_minutes(self) -> int:
        """The configured delay, kept within what the options allow."""
        delay: int = self._options().get("fan_auto_off_delay", DEFAULT_DELAYED_OFF_MINUTES)
        return max(MIN_DELAYED_OFF_MINUTES, min(MAX_DELAYED_OFF_MINUTES, delay))

    @callback
    def async_add_listener(self, update: Callable[[], None]) -> Callable[[], None]:
        """Call `update` whenever the timer changes; returns the unsubscribe function."""
        self._listeners.append(update)

        @callback
        def remove() -> None:
            if update in self._listeners:
                self._listeners.remove(update)

        return remove

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    @callback
    def async_add_outcome_listener(self, report: Callable[[str], None]) -> Callable[[], None]:
        """Call `report` when a turn-off ends; returns the unsubscribe function.

        One that ended while the integration was starting is reported right away.
        """
        self._outcome_listeners.append(report)
        if self._unheard:
            unheard, self._unheard = self._unheard, None
            report(unheard)

        @callback
        def remove() -> None:
            if report in self._outcome_listeners:
                self._outcome_listeners.remove(report)

        return remove

    @callback
    def _report(self, outcome: str) -> None:
        if not self._outcome_listeners:
            self._unheard = outcome
        for report in list(self._outcome_listeners):
            report(outcome)

    @property
    def active_delay_minutes(self) -> int:
        """The delay of the running timer, or the configured one when there is none."""
        started_with = self._runtime_manager.get_delayed_off_minutes() if self.active else None
        return started_with or self.delay_minutes

    async def async_start(self, minutes: int | None = None) -> None:
        """Start the timer (restarting a running one).

        `minutes` overrides the configured delay for this one run.
        """
        if not self._fan_running():
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="fan_not_running",
            )
        async with self._lock:
            await self._start(minutes)

    async def _start(self, minutes: int | None) -> None:
        # Only the timers: cancelling first would show "no timer" for a moment
        self._cancel_timers()

        delay = self.delay_minutes if minutes is None else minutes
        # In UTC: arithmetic on local times is an hour off when the clocks change
        scheduled = dt_util.utcnow() + timedelta(minutes=delay)
        _LOGGER.info(
            "Starting delayed turn-off: %d minutes (until %s)",
            delay,
            dt_util.as_local(scheduled).strftime("%H:%M"),
        )
        # Remember it, so a reload or restart does not silently drop the timer
        self._runtime_manager.set_delayed_off(scheduled, delay)
        self._arm(scheduled)
        self._notify()
        await self._runtime_manager.save()

    async def async_cancel(self) -> None:
        """Cancel the timer."""
        async with self._lock:
            await self._cancel()

    async def _end(self, outcome: str, generation: int) -> None:
        """Clear the timer that ran, unless a new one has replaced it meanwhile."""
        async with self._lock:
            if generation == self._generation or self._shut_down:
                await self._cancel(outcome)

    async def _cancel(self, outcome: str = CANCELLED) -> None:
        self._cancel_timers()
        had_saved = self._runtime_manager.get_delayed_off() is not None
        if had_saved:
            self._runtime_manager.set_delayed_off(None)
            await self._runtime_manager.save()

        had_timer = self.active or had_saved
        self.active = False
        self.remaining = 0
        self.scheduled_time = None
        self._notify()
        if had_timer:
            if outcome == CANCELLED:
                _LOGGER.info("Delayed turn-off cancelled")
            self._report(outcome)

    @callback
    def cancel_soon(self) -> None:
        """Cancel from a callback (the fan was switched off by other means)."""
        if self._sending:
            # Most likely our own "off" showing: decided when it has been answered
            self._stopped_meanwhile = True
            return
        if self.active or self._lock.locked():  # also one that is just being started
            self._hass.async_create_task(self.async_cancel())

    @callback
    def restore(self) -> None:
        """Resume a timer that was pending before a reload or restart.

        A timer is only resumed while the fan is still running: if it was switched off
        in the meantime (e.g. with the remote), turning it off later would surprise
        whoever switched it on again. One that came due a short while ago is carried
        out at once; an older one is dropped. One that is further away than a timer can be
        set is not believed either: it comes from a clock that was wrong when it was
        stored or is wrong now (a Raspberry Pi without a clock before the time sync),
        and would otherwise keep the fan running for years.
        """
        due = self._runtime_manager.get_delayed_off()
        if due is None:
            return
        now = dt_util.utcnow()
        if (
            now - _CATCH_UP <= due <= now + timedelta(minutes=MAX_DELAYED_OFF_MINUTES)
            and self._fan_running()
        ):
            self._arm(due)
        else:
            self._runtime_manager.set_delayed_off(None)
            self._hass.async_create_task(self._runtime_manager.save())
            self._report(FAILED if self._fan_running() else CANCELLED)

    @callback
    def shutdown(self) -> None:
        """Stop the timers; a pending turn-off stays saved for the next load."""
        self._shut_down = True
        self._cancel_timers()

    @callback
    def _arm(self, scheduled: datetime) -> None:
        """Schedule the turn-off (and the minute countdown) for the given time."""
        seconds = max(0.0, (scheduled - dt_util.utcnow()).total_seconds())
        self._attempt = 0
        self.active = True
        self.remaining = max(1, math.ceil(seconds / 60))
        self.scheduled_time = scheduled
        self._off_handle = async_call_later(self._hass, seconds, self._due)
        self._countdown_handle = async_call_later(
            self._hass, DELAYED_TURNOFF_COUNTDOWN_INTERVAL, self._tick
        )

    @callback
    def _cancel_timers(self) -> None:
        self._generation += 1
        if self._off_handle:
            self._off_handle()
            self._off_handle = None
        # Also stop the countdown chain, otherwise a later restart runs two of them
        if self._countdown_handle:
            self._countdown_handle()
            self._countdown_handle = None

    @callback
    def _tick(self, _now: datetime | None = None) -> None:
        """Count down one minute."""
        self._countdown_handle = None
        if not self.active or self.remaining <= 0:
            return
        self.remaining -= 1
        self._notify()
        if self.remaining > 0:
            self._countdown_handle = async_call_later(
                self._hass, DELAYED_TURNOFF_COUNTDOWN_INTERVAL, self._tick
            )

    async def _due(self, _now: datetime) -> None:
        """The delay has passed: turn the fan off."""
        if not self._attempt:
            _LOGGER.info("Executing delayed turn-off")
        self._off_handle = None
        self._attempt += 1
        generation = self._generation
        error: HomeAssistantError | None = None
        self._sending, self._stopped_meanwhile = True, False
        try:
            await self._hub.send_update({"Fan": {"fanonoff": 0, "fanspeed": 0}})
        except HomeAssistantError as err:
            error = err
        finally:
            self._sending = False
        if generation != self._generation and not self._shut_down:
            # Cancelled or replaced while sending: a new timer is not ours to touch
            return
        outcome = FINISHED
        if error is not None:
            if self._shut_down:
                return  # still saved: the timer resumes after the reload
            if self._stopped_meanwhile:
                await self._end(CANCELLED, generation)
                return
            outcome = FAILED
            next_try = dt_util.utcnow() + timedelta(seconds=DELAYED_OFF_RETRY_SECONDS)
            if self.scheduled_time and next_try <= self.scheduled_time + _CATCH_UP:
                # The hood may be out of reach for a while: keep the timer and try
                # again. One warning is enough; the rest would fill the log.
                _LOGGER.log(
                    logging.WARNING if self._attempt == 1 else logging.DEBUG,
                    "Delayed turn-off failed (%s), trying again every %d seconds",
                    error,
                    DELAYED_OFF_RETRY_SECONDS,
                )
                self._off_handle = async_call_later(
                    self._hass, DELAYED_OFF_RETRY_SECONDS, self._due
                )
                return
            _LOGGER.error("Delayed turn-off failed: %s", error)
        self._attempt = 0
        await self._end(outcome, generation)
