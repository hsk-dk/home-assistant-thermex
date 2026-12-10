"""Tests for the sensors."""
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import EntityCategory, UnitOfTime

from custom_components.thermex_api.sensor import (
    ConnectionStatusSensor,
    DaysSinceResetSensor,
    DaysUntilCleaningSensor,
    DelayedTurnOffSensor,
    HoursUntilCleaningSensor,
    LastResetSensor,
    RuntimeHoursSensor,
    async_setup_entry,
)


@pytest.mark.asyncio
async def test_setup_adds_the_sensors(coordinator, mock_hass, mock_config_entry):
    mock_config_entry.runtime_data = MagicMock(coordinator=coordinator)
    add = MagicMock()

    with patch("custom_components.thermex_api.sensor.er.async_get") as registry:
        registry.return_value.async_get_entity_id.return_value = None
        await async_setup_entry(mock_hass, mock_config_entry, add)

    registry.return_value.async_remove.assert_not_called()
    kinds = {type(e) for e in add.call_args.args[0]}
    assert kinds == {
        LastResetSensor, DaysSinceResetSensor, DaysUntilCleaningSensor, RuntimeHoursSensor,
        HoursUntilCleaningSensor,
        ConnectionStatusSensor, DelayedTurnOffSensor,
    }


class TestRuntimeHoursSensor:
    @pytest.fixture
    def sensor(self, coordinator, mock_hass):
        entity = RuntimeHoursSensor(coordinator)
        entity.hass = mock_hass
        entity.async_write_ha_state = MagicMock()
        return entity

    def test_modelling(self, sensor):
        assert sensor.device_class == SensorDeviceClass.DURATION
        assert sensor.native_unit_of_measurement == UnitOfTime.HOURS
        assert sensor.state_class == SensorStateClass.TOTAL_INCREASING
        assert sensor.unique_id == "test_thermex_hub_runtime_hours"

    def test_value_is_the_stored_runtime(self, sensor):
        assert sensor.native_value == 12.5

    def test_starts_a_timer_when_the_fan_runs(self, sensor, coordinator):
        coordinator.fan_running = True

        with patch("custom_components.thermex_api.sensor.async_call_later") as later:
            sensor._handle_coordinator_update()
            sensor._handle_coordinator_update()  # no second timer

        later.assert_called_once()
        assert sensor.async_write_ha_state.call_count == 2

    def test_stops_the_timer_when_the_fan_stops(self, sensor, coordinator):
        cancel = MagicMock()
        sensor._update_timer = cancel
        coordinator.fan_running = False

        sensor._handle_coordinator_update()

        cancel.assert_called_once()
        assert sensor._update_timer is None

    def test_periodic_update_refreshes_and_reschedules_while_running(self, sensor, coordinator):
        coordinator.fan_running = True

        with patch("custom_components.thermex_api.sensor.async_call_later") as later:
            sensor._periodic_update(datetime.now(UTC))

        sensor.async_write_ha_state.assert_called_once()
        later.assert_called_once()

    def test_periodic_update_stops_when_the_fan_has_stopped(self, sensor, coordinator):
        coordinator.fan_running = False

        with patch("custom_components.thermex_api.sensor.async_call_later") as later:
            sensor._periodic_update(datetime.now(UTC))

        later.assert_not_called()

    @pytest.mark.asyncio
    async def test_removal_cancels_the_timer(self, sensor):
        cancel = MagicMock()
        sensor._update_timer = cancel

        await sensor.async_will_remove_from_hass()

        cancel.assert_called_once()


class TestLastResetSensor:
    @pytest.fixture
    def sensor(self, coordinator):
        return LastResetSensor(coordinator)

    def test_value_is_a_timestamp(self, sensor):
        assert sensor.native_value == datetime(2026, 1, 15, 10, 0, tzinfo=UTC)

    def test_never_reset(self, sensor, runtime_manager):
        runtime_manager.get_last_reset.return_value = None

        assert sensor.native_value is None

    def test_is_a_local_diagnostic(self, sensor, mock_hub):
        mock_hub.available = False

        assert sensor.device_class == SensorDeviceClass.TIMESTAMP
        assert sensor.entity_category == EntityCategory.DIAGNOSTIC
        assert sensor.available is True  # stored locally


class TestConnectionStatusSensor:
    @pytest.fixture
    def sensor(self, coordinator):
        return ConnectionStatusSensor(coordinator)

    @pytest.mark.parametrize("state", ["connected", "disconnected", "error", "closed"])
    def test_states_follow_the_hub(self, sensor, mock_hub, state):
        mock_hub.connection_state = state

        assert sensor.native_value == state

    def test_unknown_state_is_reported_as_disconnected(self, sensor, mock_hub):
        mock_hub.connection_state = "something new"

        assert sensor.native_value == "disconnected"

    def test_attributes(self, sensor, mock_hub):
        mock_hub.last_error = "boom"

        assert sensor.extra_state_attributes == {"last_error": "boom", "protocol_version": "1.0"}

    def test_is_a_disabled_diagnostic_enum_that_stays_available(self, sensor, mock_hub):
        mock_hub.available = False

        assert sensor.device_class == SensorDeviceClass.ENUM
        assert sensor.entity_category == EntityCategory.DIAGNOSTIC
        assert sensor.entity_registry_enabled_default is False
        assert sensor.available is True


class TestDelayedTurnOffSensor:
    @pytest.fixture
    def sensor(self, coordinator, mock_hass):
        entity = DelayedTurnOffSensor(coordinator)
        entity.hass = mock_hass
        entity.async_write_ha_state = MagicMock()
        return entity

    def test_no_timer(self, sensor):
        assert sensor.native_value is None
        assert sensor.extra_state_attributes == {
            "delayed_off_active": False, "delayed_off_remaining": 0, "delayed_off_delay": 60,
        }

    def test_active_timer(self, sensor, delayed_off):
        when = datetime(2026, 11, 7, 12, 0, tzinfo=UTC)
        delayed_off.active, delayed_off.remaining, delayed_off.scheduled_time = True, 5, when

        assert sensor.native_value == when
        assert sensor.extra_state_attributes["delayed_off_remaining"] == 5

    @pytest.mark.asyncio
    async def test_follows_the_timer(self, sensor, delayed_off):
        from custom_components.thermex_api.entity import ThermexEntity

        sensor.async_on_remove = MagicMock()
        with patch.object(ThermexEntity, "async_added_to_hass"):
            await sensor.async_added_to_hass()

        delayed_off.async_add_listener.assert_called_once_with(sensor.async_write_ha_state)


class TestHoursUntilCleaningSensor:
    @pytest.fixture
    def sensor(self, coordinator, mock_hass):
        entity = HoursUntilCleaningSensor(coordinator)
        entity.hass = mock_hass
        entity.async_write_ha_state = MagicMock()
        return entity

    def test_modelling(self, sensor):
        assert sensor.device_class == SensorDeviceClass.DURATION
        assert sensor.native_unit_of_measurement == UnitOfTime.HOURS
        assert sensor.state_class == SensorStateClass.MEASUREMENT
        assert sensor.unique_id == "test_thermex_hub_hours_until_cleaning"

    def test_counts_down_from_the_configured_threshold(self, sensor, coordinator, runtime_manager):
        coordinator.config_entry.options = {"fan_alert_hours": 30}
        runtime_manager.get_runtime_hours.return_value = 12.5

        assert sensor.native_value == 17.5

    def test_uses_the_default_threshold_without_an_option(self, sensor, coordinator, runtime_manager):
        coordinator.config_entry.options = {}
        runtime_manager.get_runtime_hours.return_value = 0

        assert sensor.native_value == 30

    def test_has_no_floating_point_tail(self, sensor, coordinator, runtime_manager):
        coordinator.config_entry.options = {"fan_alert_hours": 30}
        runtime_manager.get_runtime_hours.return_value = 29.9

        assert sensor.native_value == 0.1  # not 0.10000000000000142

    def test_stays_at_zero_once_cleaning_is_due(self, sensor, coordinator, runtime_manager):
        coordinator.config_entry.options = {"fan_alert_hours": 30}
        runtime_manager.get_runtime_hours.return_value = 45

        assert sensor.native_value == 0

    def test_keeps_counting_while_the_fan_runs(self, sensor, coordinator):
        coordinator.fan_running = True

        with patch("custom_components.thermex_api.sensor.async_call_later") as later:
            sensor._handle_coordinator_update()

        later.assert_called_once()

    def test_is_available_without_the_hood(self, sensor, mock_hub):
        mock_hub.available = False

        assert sensor.available is True  # stored locally


class TestDaysSinceResetSensor:
    @pytest.fixture
    def sensor(self, coordinator, mock_hass):
        entity = DaysSinceResetSensor(coordinator)
        entity.hass = mock_hass
        entity.async_write_ha_state = MagicMock()
        return entity

    def test_modelling(self, sensor):
        assert sensor.device_class == SensorDeviceClass.DURATION
        assert sensor.native_unit_of_measurement == UnitOfTime.DAYS
        assert sensor.state_class == SensorStateClass.MEASUREMENT
        assert sensor.unique_id == "test_thermex_hub_days_since_reset"

    def test_value_is_the_stored_age(self, sensor, runtime_manager):
        runtime_manager.get_days_since_reset.return_value = 10

        assert sensor.native_value == 10

    def test_never_reset_is_unknown(self, sensor, runtime_manager):
        runtime_manager.get_days_since_reset.return_value = None

        assert sensor.native_value is None

    @pytest.mark.asyncio
    async def test_is_refreshed_every_hour(self, sensor):
        from datetime import timedelta

        from custom_components.thermex_api.entity import ThermexEntity

        sensor.async_on_remove = MagicMock()
        with patch.object(ThermexEntity, "async_added_to_hass"), \
                patch("custom_components.thermex_api.sensor.async_track_time_interval") as track:
            await sensor.async_added_to_hass()

        assert track.call_args.args[2] == timedelta(hours=1)
        sensor.async_on_remove.assert_called_once_with(track.return_value)

        sensor._hourly(None)
        sensor.async_write_ha_state.assert_called_once()


class TestDaysUntilCleaningSensor:
    @pytest.fixture
    def sensor(self, coordinator, mock_hass):
        entity = DaysUntilCleaningSensor(coordinator)
        entity.hass = mock_hass
        entity.async_write_ha_state = MagicMock()
        return entity

    def test_modelling(self, sensor, coordinator, mock_hub):
        mock_hub.available = False

        assert sensor.device_class == SensorDeviceClass.DURATION
        assert sensor.native_unit_of_measurement == UnitOfTime.DAYS
        assert sensor.state_class == SensorStateClass.MEASUREMENT
        assert sensor.unique_id == "test_thermex_hub_days_until_cleaning"
        assert sensor.translation_key == "thermex_sensor_days_until_cleaning"
        assert sensor.available is True  # computed from stored data

    def test_counts_down_from_the_configured_days(self, sensor, coordinator, runtime_manager):
        coordinator.config_entry.options = {"fan_alert_days": 90}
        runtime_manager.get_days_since_reset.return_value = 25

        assert sensor.native_value == 65

    def test_uses_the_default_when_nothing_is_configured(self, sensor, coordinator, runtime_manager):
        coordinator.config_entry.options = {}
        runtime_manager.get_days_since_reset.return_value = 10

        assert sensor.native_value == 80

    def test_stops_at_zero_when_the_filter_is_overdue(self, sensor, coordinator, runtime_manager):
        coordinator.config_entry.options = {"fan_alert_days": 90}
        runtime_manager.get_days_since_reset.return_value = 400

        assert sensor.native_value == 0

    def test_unknown_until_there_is_a_reset_date(self, sensor, runtime_manager):
        runtime_manager.get_days_since_reset.return_value = None

        assert sensor.native_value is None

    @pytest.mark.asyncio
    async def test_is_refreshed_every_hour_like_the_days_since_reset(self, sensor, mock_hass):
        from datetime import timedelta
        from unittest.mock import patch

        sensor.async_on_remove = MagicMock()
        with patch("custom_components.thermex_api.sensor.async_track_time_interval") as track, \
                patch("custom_components.thermex_api.entity.ThermexEntity.async_added_to_hass"):
            await sensor.async_added_to_hass()

        assert track.call_args.args[2] == timedelta(hours=1)
