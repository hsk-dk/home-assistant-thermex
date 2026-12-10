"""The delayed turn-off: persisted, resumed after reloads, cancelled when the fan stops."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.thermex_api.delayed_off import DelayedOffManager
from custom_components.thermex_api.runtime_manager import RuntimeManager


@pytest.fixture
def runtime():
    store = MagicMock()
    store.async_save = AsyncMock()
    return RuntimeManager(store)


@pytest.fixture
def running():
    return {"fan": True}


@pytest.fixture
def manager(mock_hass, mock_hub, runtime, running):
    mock_hass.async_create_task = MagicMock(side_effect=lambda coro, name=None: coro.close())
    return DelayedOffManager(
        mock_hass, lambda: {"fan_auto_off_delay": 15}, mock_hub, runtime, lambda: running["fan"]
    )


@pytest.fixture
def timers():
    """Replace async_call_later; returns the list of (seconds, callback, cancel mock)."""
    calls = []

    def fake(hass, delay, action):
        cancel = MagicMock()
        calls.append((delay, action, cancel))
        return cancel

    with patch("custom_components.thermex_api.delayed_off.async_call_later", side_effect=fake):
        yield calls


@pytest.mark.asyncio
async def test_start_saves_the_due_time_and_arms_the_timers(manager, runtime, timers):
    await manager.async_start()

    assert manager.active and manager.remaining == 15
    assert manager.delay_minutes == 15
    assert runtime.get_delayed_off() == manager.scheduled_time
    runtime._store.async_save.assert_awaited()
    assert timers[0][0] == pytest.approx(15 * 60, abs=2)  # turn-off
    assert timers[1][0] == 60  # countdown


@pytest.mark.asyncio
async def test_start_needs_a_running_fan(manager, running, timers):
    running["fan"] = False

    with pytest.raises(ServiceValidationError) as exc:
        await manager.async_start()

    assert exc.value.translation_key == "fan_not_running"
    assert timers == []


@pytest.mark.asyncio
async def test_delay_is_kept_within_the_allowed_range(mock_hass, mock_hub, runtime):
    low = DelayedOffManager(mock_hass, lambda: {"fan_auto_off_delay": 0}, mock_hub, runtime, lambda: True)
    high = DelayedOffManager(mock_hass, lambda: {"fan_auto_off_delay": 999}, mock_hub, runtime, lambda: True)

    assert (low.delay_minutes, high.delay_minutes) == (1, 120)


@pytest.mark.asyncio
async def test_restart_stops_the_old_timers(manager, timers):
    await manager.async_start()
    await manager.async_start()

    old_off, old_count = timers[0][2], timers[1][2]
    old_off.assert_called_once()
    old_count.assert_called_once()


@pytest.mark.asyncio
async def test_cancel_clears_state_and_the_saved_timer(manager, runtime, timers):
    await manager.async_start()
    await manager.async_cancel()

    assert not manager.active and manager.remaining == 0 and manager.scheduled_time is None
    assert runtime.get_delayed_off() is None
    assert all(cancel.called for _, _, cancel in timers)


@pytest.mark.asyncio
async def test_cancel_without_a_timer_writes_nothing(manager, runtime):
    await manager.async_cancel()

    runtime._store.async_save.assert_not_awaited()


@pytest.mark.asyncio
async def test_shutdown_stops_timers_but_keeps_the_saved_timer(manager, runtime, timers):
    await manager.async_start()
    manager.shutdown()

    assert all(cancel.called for _, _, cancel in timers)
    assert runtime.get_delayed_off() is not None


@pytest.mark.asyncio
async def test_pending_timer_is_resumed_after_a_reload(manager, runtime, timers):
    runtime.set_delayed_off(dt_util.now() + timedelta(minutes=5))

    manager.restore()

    assert manager.active and manager.remaining == 5
    assert 290 <= timers[0][0] <= 300


@pytest.mark.asyncio
async def test_pending_timer_is_dropped_if_the_fan_was_switched_off_meanwhile(
    manager, runtime, running, timers
):
    runtime.set_delayed_off(dt_util.now() + timedelta(minutes=5))
    running["fan"] = False

    manager.restore()

    assert not manager.active
    assert runtime.get_delayed_off() is None
    assert timers == []


@pytest.mark.asyncio
async def test_a_timer_further_away_than_the_longest_delay_is_dropped(manager, runtime, timers):
    """A clock that was wrong (no battery, time not synced yet) must not park the timer for years."""
    runtime.set_delayed_off(dt_util.now() + timedelta(days=365 * 50))

    manager.restore()

    assert not manager.active
    assert runtime.get_delayed_off() is None
    assert timers == []


@pytest.mark.asyncio
async def test_the_longest_allowed_delay_is_still_resumed(manager, runtime, timers):
    runtime.set_delayed_off(dt_util.now() + timedelta(minutes=119))

    manager.restore()

    assert manager.active


@pytest.mark.asyncio
async def test_a_turn_off_that_came_due_a_short_while_ago_is_carried_out(manager, runtime, timers):
    runtime.set_delayed_off(dt_util.now() - timedelta(minutes=14))

    manager.restore()

    assert manager.active
    assert timers[0][0] == 0  # at once


@pytest.mark.asyncio
async def test_a_missed_turn_off_leaves_a_fan_that_is_off_alone(manager, runtime, running, timers):
    runtime.set_delayed_off(dt_util.now() - timedelta(minutes=5))
    running["fan"] = False

    manager.restore()

    assert not manager.active and timers == []
    assert runtime.get_delayed_off() is None


@pytest.mark.asyncio
async def test_a_turn_off_that_is_long_overdue_is_dropped(manager, runtime, timers):
    runtime.set_delayed_off(dt_util.now() - timedelta(minutes=16))

    manager.restore()

    assert not manager.active
    assert runtime.get_delayed_off() is None
    assert timers == []


@pytest.mark.asyncio
async def test_countdown_ticks_down_and_reschedules(manager, timers):
    await manager.async_start()
    listener = MagicMock()
    manager.async_add_listener(listener)

    manager._tick()

    assert manager.remaining == 14
    listener.assert_called_once()
    assert len(timers) == 3  # turn-off, countdown, next countdown


@pytest.mark.asyncio
async def test_countdown_does_nothing_when_cancelled(manager):
    manager._tick()

    assert manager.remaining == 0


@pytest.mark.asyncio
async def test_when_due_the_fan_is_turned_off_and_the_timer_cleared(manager, mock_hub, runtime, timers):
    await manager.async_start()

    await manager._due(dt_util.now())

    mock_hub.send_update.assert_awaited_once_with({"Fan": {"fanonoff": 0, "fanspeed": 0}})
    assert not manager.active
    assert runtime.get_delayed_off() is None


@pytest.mark.asyncio
async def test_a_failed_turn_off_is_logged_not_raised(manager, mock_hub, timers, caplog):
    mock_hub.send_update = AsyncMock(side_effect=HomeAssistantError("offline"))
    await manager.async_start()

    await manager._due(dt_util.now())

    assert "Delayed turn-off failed" in caplog.text


@pytest.mark.asyncio
async def test_a_failed_turn_off_is_tried_again_and_the_timer_is_kept(manager, mock_hub, runtime, timers):
    mock_hub.send_update = AsyncMock(side_effect=HomeAssistantError("reconnecting"))
    await manager.async_start()
    timers.clear()

    await manager._due(dt_util.now())

    assert manager.active
    assert runtime.get_delayed_off() is not None  # still saved
    assert [t[0] for t in timers] == [30]
    assert timers[0][1] == manager._due  # the same action runs again


@pytest.mark.asyncio
async def test_the_turn_off_is_tried_for_15_minutes_then_given_up(
    manager, mock_hub, runtime, timers, caplog, freezer
):
    mock_hub.send_update = AsyncMock(side_effect=HomeAssistantError("offline"))
    await manager.async_start(10)
    freezer.tick(timedelta(minutes=10))

    attempts = 0
    while manager.active and attempts < 100:
        await manager._due(dt_util.now())
        attempts += 1
        freezer.tick(timedelta(seconds=30))

    assert attempts == 31  # at once, then every 30 seconds up to 15 minutes late
    assert [r.levelname for r in caplog.records if "trying again" in r.message].count("WARNING") == 1
    assert not manager.active
    assert runtime.get_delayed_off() is None
    assert "Delayed turn-off failed: offline" in caplog.text


@pytest.mark.asyncio
async def test_a_turn_off_that_fails_while_unloading_stays_saved(manager, mock_hub, runtime, timers):
    mock_hub.send_update = AsyncMock(side_effect=HomeAssistantError("Hub is closing"))
    await manager.async_start()
    manager.shutdown()
    timers.clear()

    await manager._due(dt_util.now())

    assert runtime.get_delayed_off() is not None  # resumed after the reload
    assert timers == []


@pytest.mark.asyncio
async def test_cancel_soon_only_acts_on_an_active_timer(manager, mock_hass, timers):
    manager.cancel_soon()
    mock_hass.async_create_task.assert_not_called()

    await manager.async_start()
    manager.cancel_soon()
    mock_hass.async_create_task.assert_called_once()


@pytest.mark.asyncio
async def test_listeners_can_unsubscribe(manager, timers):
    listener = MagicMock()
    remove = manager.async_add_listener(listener)
    remove()
    remove()  # harmless twice

    await manager.async_start()

    listener.assert_not_called()


@pytest.mark.asyncio
async def test_minutes_override_the_configured_delay_for_one_run(manager, running, timers):
    await manager.async_start(minutes=5)

    assert manager.remaining == 5
    assert timers[0][0] == pytest.approx(5 * 60, abs=2)
    assert manager.delay_minutes == 15  # the option is untouched

    await manager.async_start()

    assert manager.remaining == 15  # the next run is back to the option


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, HomeAssistantError("offline")])
async def test_a_timer_started_while_the_old_one_is_firing_survives(
    manager, mock_hub, runtime, timers, error
):
    async def send(_body):
        await manager.async_start(30)  # the user asks again while the command is on its way
        if error:
            raise error

    mock_hub.send_update = AsyncMock(side_effect=send)
    await manager.async_start(5)
    timers.clear()

    await manager._due(dt_util.now())

    assert manager.active and manager.remaining == 30
    assert runtime.get_delayed_off() == manager.scheduled_time
    assert len(timers) == 2  # the new turn-off and countdown, no retry of the old one
    timers[0][2].assert_not_called()


@pytest.mark.asyncio
async def test_two_starts_at_once_arm_only_one_timer(manager, runtime, timers):
    async def slow_save(_data):
        await asyncio.sleep(0)

    runtime._store.async_save = AsyncMock(side_effect=slow_save)

    await asyncio.gather(manager.async_start(5), manager.async_start(30))
    await manager.async_cancel()

    assert not manager.active
    assert all(cancel.called for _delay, _action, cancel in timers)


@pytest.mark.asyncio
async def test_an_off_while_the_timer_is_being_started_cancels_it(manager, runtime, timers, mock_hass):
    async def save_while_the_fan_stops(_data):
        manager.cancel_soon()

    runtime._store.async_save = AsyncMock(side_effect=save_while_the_fan_stops)

    await manager.async_start(5)

    mock_hass.async_create_task.assert_called_once()


@pytest.mark.parametrize("start", ["2026-10-25 00:55:00+00:00", "2026-10-25 01:30:00+00:00"])
async def test_the_turn_off_time_is_right_when_the_clocks_change(
    manager, runtime, timers, freezer, start
):
    """Autumn in Denmark: the hour from 02:00 to 03:00 happens twice."""
    zone = dt_util.get_time_zone("Europe/Copenhagen")
    freezer.move_to(start)
    original = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(zone)
    try:
        await manager.async_start(10)

        assert manager.scheduled_time - dt_util.utcnow() == timedelta(minutes=10)
        assert runtime.get_delayed_off() - dt_util.utcnow() == timedelta(minutes=10)
        assert timers[0][0] == 600  # seconds until the turn-off
    finally:
        dt_util.set_default_time_zone(original)


@pytest.mark.asyncio
@pytest.mark.parametrize(("stopped", "outcome"), [(False, None), (True, "cancelled")])
async def test_the_fan_stopping_while_a_failing_off_is_sent(
    manager, mock_hub, timers, stopped, outcome
):
    heard = []

    async def send(_body):
        if stopped:
            manager.cancel_soon()
        raise HomeAssistantError("lost")

    mock_hub.send_update = AsyncMock(side_effect=send)
    manager.async_add_outcome_listener(heard.append)
    await manager.async_start(5)

    await manager._due(dt_util.now())

    assert heard == ([outcome] if outcome else [])
    assert manager.active is not stopped  # still trying, or done


@pytest.mark.asyncio
async def test_giving_up_is_reported_as_failed(manager, mock_hub, timers, freezer):
    heard = []
    mock_hub.send_update = AsyncMock(side_effect=HomeAssistantError("offline"))
    manager.async_add_outcome_listener(heard.append)
    await manager.async_start(1)
    freezer.tick(timedelta(minutes=17))

    await manager._due(dt_util.now())

    assert heard == ["failed"]


@pytest.mark.asyncio
async def test_an_outcome_from_before_anyone_listened_is_passed_on_once(manager, runtime, timers):
    runtime.set_delayed_off(dt_util.now() - timedelta(hours=1))
    manager.restore()
    first, second = [], []

    manager.async_add_outcome_listener(first.append)
    manager.async_add_outcome_listener(second.append)

    assert (first, second) == (["failed"], [])
