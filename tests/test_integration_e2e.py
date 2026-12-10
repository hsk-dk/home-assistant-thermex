"""End-to-end: the real integration in a real Home Assistant, talking to a fake hood."""
import asyncio
import json
import logging
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import (
    CONF_MAC,
    EVENT_HOMEASSISTANT_STOP,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.core import State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)

from custom_components.thermex_api.const import (
    DOMAIN,
    MAX_KEPT_MESSAGE,
    MAX_MESSAGE_SIZE,
    OFFLINE_ISSUE_DELAY,
    RUNTIME_SAVE_DELAY,
)
from custom_components.thermex_api.diagnostics import async_get_config_entry_diagnostics
from custom_components.thermex_api.hub import ThermexHub

DEVICE_ID = "thermex_e2e"
PASSWORD = "secret"


class FakeHood:
    """Speaks enough of the ESP-API: it answers like the real hood does."""

    def __init__(self) -> None:
        self.state = {
            "Fan": {"fanonoff": 0, "fanspeed": 0},
            "Light": {"lightonoff": 0, "lightbrightness": 0},
            "Decolight": {
                "decolightonoff": 0, "decolightbrightness": 0,
                "decolightr": 0, "decolightg": 0, "decolightb": 0,
            },
        }
        self.updates: list[dict] = []
        self.sockets: list[web.WebSocketResponse] = []
        self.password = PASSWORD  # change it to see how the integration reacts

    async def handler(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.append(ws)
        authenticated = False
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            payload = json.loads(msg.data)
            req = payload["Request"].lower()
            if req == "authenticate":
                authenticated = payload["Data"]["Code"] == self.password
                await ws.send_json({"Response": "Authenticate", "Status": 200 if authenticated else 401})
            elif req == "protocolversion":
                await ws.send_json({"Response": "ProtocolVersion", "Status": 200,
                                    "Data": {"MajorVersion": 1, "MinorVersion": 1}})
            elif not authenticated:
                await ws.send_json({"Response": payload["Request"], "Status": 401})
            elif req == "status":
                await ws.send_json({"Response": "Status", "Status": 200, "Data": self.state})
            elif req == "update":
                self.updates.append(payload["Data"])
                status = 200
                for section, values in payload["Data"].items():
                    self.state[section].update(values)
                    self._settle(section)
                    # The real hood carries out a command that runs the fan, and answers 400
                    if section == "Fan" and values.get("fanonoff"):
                        status = 400
                await ws.send_json({"Response": "Update", "Status": status})
        return ws

    def _settle(self, section: str) -> None:
        """What the hood keeps is not always what it was sent."""
        state = self.state[section]
        if section == "Fan":
            if not state["fanonoff"]:
                state["fanspeed"] = 0
            return
        prefix = section.lower()  # "light" or "decolight"
        state[f"{prefix}brightness"] = max(0, min(100, state[f"{prefix}brightness"]))
        if not state[f"{prefix}onoff"]:
            state[f"{prefix}brightness"] = 0
            if section == "Decolight":
                state.update(decolightr=0, decolightg=0, decolightb=0)

    async def notify(self, section: str, values: dict) -> None:
        """The hood tells everyone about a change made on its remote."""
        self.state[section].update(values)
        for ws in self.sockets:
            if not ws.closed:
                await ws.send_json({"Notify": section, "Data": {section: self.state[section]}})


@pytest.fixture
async def hood(socket_enabled):
    fake = FakeHood()
    app = web.Application()
    app.router.add_get("/api", fake.handler)
    server = TestServer(app)
    await server.start_server()
    fake.port = server.port
    with patch("custom_components.thermex_api.hub.DEFAULT_PORT", server.port):
        yield fake
    await server.close()


@pytest.fixture
async def entry(hass, hood, enable_custom_integrations):
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=DEVICE_ID,
        data={"host": "127.0.0.1", "api_key": PASSWORD, "device_id": DEVICE_ID},
        options={"enable_decolight": True, "fan_auto_off_delay": 5},
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    yield config_entry
    # close the connection before the fake hood shuts down
    if config_entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(config_entry.entry_id)
        await hass.async_block_till_done()


def entity_id(hass, domain: str, suffix: str) -> str:
    found = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{DEVICE_ID}_{suffix}")
    assert found, f"{domain}.{suffix} was not created"
    return found


async def settle(hass, seconds: float = 0.2) -> None:
    await asyncio.sleep(seconds)
    await hass.async_block_till_done()


async def test_entities_start_with_the_hoods_state(hass, entry):
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(entity_id(hass, "fan", "fan")).state == STATE_OFF
    assert hass.states.get(entity_id(hass, "light", "light")).state == STATE_OFF
    assert hass.states.get(entity_id(hass, "light", "decolight")).state == STATE_OFF
    assert hass.states.get(entity_id(hass, "sensor", "runtime_hours")).state == "0.0"
    assert hass.states.get(entity_id(hass, "binary_sensor", "threshold_alert")).state == STATE_OFF


async def test_a_change_on_the_remote_reaches_home_assistant(hass, entry, hood):
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 3})
    await settle(hass)

    fan = hass.states.get(entity_id(hass, "fan", "fan"))
    assert fan.state == STATE_ON
    assert fan.attributes["preset_mode"] == "high"
    assert fan.attributes["percentage"] == 75


async def test_fan_commands_go_to_the_hood_and_the_state_follows_the_readback(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")

    await hass.services.async_call("fan", "set_preset_mode", {"entity_id": fan_id, "preset_mode": "boost"}, blocking=True)
    await settle(hass)

    assert hood.updates[-1] == {"Fan": {"fanonoff": 1, "fanspeed": 4}}
    assert hass.states.get(fan_id).attributes["preset_mode"] == "boost"

    await hass.services.async_call("fan", "turn_off", {"entity_id": fan_id}, blocking=True)
    await settle(hass)

    assert hood.updates[-1] == {"Fan": {"fanonoff": 0, "fanspeed": 0}}
    assert hass.states.get(fan_id).state == STATE_OFF
    assert hass.states.get(fan_id).attributes["preset_mode"] is None


async def test_turn_on_returns_to_the_last_level(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    await hass.services.async_call("fan", "set_preset_mode", {"entity_id": fan_id, "preset_mode": "high"}, blocking=True)
    await settle(hass)
    await hass.services.async_call("fan", "turn_off", {"entity_id": fan_id}, blocking=True)
    await settle(hass)

    await hass.services.async_call("fan", "turn_on", {"entity_id": fan_id}, blocking=True)
    await settle(hass)

    assert hood.updates[-1]["Fan"]["fanspeed"] == 3


async def test_light_brightness_uses_the_hoods_range_and_the_readback(hass, entry, hood):
    light_id = entity_id(hass, "light", "light")

    await hass.services.async_call("light", "turn_on", {"entity_id": light_id, "brightness": 128}, blocking=True)
    await settle(hass)

    assert hood.updates[-1] == {"Light": {"lightonoff": 1, "lightbrightness": 50}}
    state = hass.states.get(light_id)
    assert state.state == STATE_ON
    assert state.attributes["brightness"] == 128

    await hass.services.async_call("light", "turn_off", {"entity_id": light_id}, blocking=True)
    await settle(hass)
    assert hass.states.get(light_id).state == STATE_OFF


async def test_decolight_keeps_its_colour_across_off_and_on(hass, entry, hood):
    deco_id = entity_id(hass, "light", "decolight")

    await hass.services.async_call("light", "turn_on", {"entity_id": deco_id, "rgb_color": [0, 0, 255]}, blocking=True)
    await settle(hass)
    assert hass.states.get(deco_id).attributes["hs_color"] == (240.0, 100.0)

    await hass.services.async_call("light", "turn_off", {"entity_id": deco_id}, blocking=True)
    await settle(hass)
    await hass.services.async_call("light", "turn_on", {"entity_id": deco_id}, blocking=True)
    await settle(hass)

    payload = hood.updates[-1]["Decolight"]
    assert (payload["decolightr"], payload["decolightg"], payload["decolightb"]) == (0, 0, 255)


async def test_delayed_turn_off_shows_a_timer_and_can_be_cancelled(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    timer_id = entity_id(hass, "sensor", "delayed_turn_off_time")
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)

    await hass.services.async_call(DOMAIN, "start_delayed_off", {"entity_id": fan_id}, blocking=True)
    await settle(hass)

    assert hass.states.get(timer_id).state != "unknown"
    assert hass.states.get(fan_id).attributes["delayed_off_active"] is True
    assert hass.states.get(fan_id).attributes["delayed_off_remaining"] == 5

    await hass.services.async_call(DOMAIN, "cancel_delayed_off", {"entity_id": fan_id}, blocking=True)
    await settle(hass)

    assert hass.states.get(fan_id).attributes["delayed_off_active"] is False
    assert hass.states.get(timer_id).state == "unknown"


async def test_delayed_turn_off_needs_a_running_fan(hass, entry):
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "start_delayed_off", {"entity_id": entity_id(hass, "fan", "fan")}, blocking=True
        )


async def test_switching_the_fan_off_elsewhere_cancels_the_timer(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)
    await hass.services.async_call(DOMAIN, "start_delayed_off", {"entity_id": fan_id}, blocking=True)

    await hood.notify("Fan", {"fanonoff": 0, "fanspeed": 0})
    await settle(hass)

    assert hass.states.get(fan_id).attributes["delayed_off_active"] is False


async def test_a_fan_switched_off_while_disconnected_cancels_the_timer(hass, entry, hood):
    """No "off" arrives then: the status after the reconnect is all there is to go by."""
    fan_id = entity_id(hass, "fan", "fan")
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)
    await hass.services.async_call(DOMAIN, "start_delayed_off", {"entity_id": fan_id}, blocking=True)

    hood.state["Fan"].update({"fanonoff": 0, "fanspeed": 0})  # on the remote, unheard
    with patch("custom_components.thermex_api.hub.MIN_CONNECTION_LIFETIME_PAUSE", 0):
        for ws in list(hood.sockets):
            await ws.close()
        await settle(hass, 0.3)

    for _ in range(60):
        await asyncio.sleep(0.25)
        await hass.async_block_till_done()
        if hass.states.get(fan_id).state == STATE_OFF:
            break
    await settle(hass)

    assert hass.states.get(fan_id).state == STATE_OFF
    assert hass.states.get(fan_id).attributes["delayed_off_active"] is False
    assert entry.runtime_data.runtime_manager.get_delayed_off() is None


async def test_runtime_is_counted_and_reset_while_running(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)

    await hass.services.async_call(DOMAIN, "reset_runtime", {"entity_id": fan_id}, blocking=True)
    await settle(hass)

    assert entry.runtime_data.runtime_manager.is_running()  # a running fan keeps being counted
    assert hass.states.get(fan_id).attributes["last_reset"] is not None


async def test_the_open_session_is_saved_when_the_entry_is_unloaded(hass, entry, hood):
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)
    runtime_manager = entry.runtime_data.runtime_manager
    assert runtime_manager.is_running()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert not runtime_manager.is_running()  # closed and saved, nothing is lost
    assert entry.state is ConfigEntryState.NOT_LOADED
    await settle(hass)
    assert all(ws.closed for ws in hood.sockets)


async def test_entities_become_unavailable_when_the_hood_drops_the_connection(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    sockets = list(hood.sockets)

    with patch("custom_components.thermex_api.hub.DEFAULT_PORT", 1):  # reconnects fail
        for ws in sockets:
            await ws.close()
        await settle(hass, 0.5)

        assert hass.states.get(fan_id).state == STATE_UNAVAILABLE
        # stored data stays available while the hood is offline
        assert hass.states.get(entity_id(hass, "binary_sensor", "threshold_alert")).state != STATE_UNAVAILABLE


async def test_wrong_password_starts_reauthentication(hass, hood, enable_custom_integrations):
    config_entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=DEVICE_ID,
        data={"host": "127.0.0.1", "api_key": "wrong", "device_id": DEVICE_ID},
    )
    config_entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    assert any(flow["context"]["source"] == "reauth" for flow in hass.config_entries.flow.async_progress())


async def test_unreachable_hood_is_retried(hass, socket_enabled, enable_custom_integrations):
    config_entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=DEVICE_ID,
        data={"host": "127.0.0.1", "api_key": PASSWORD, "device_id": DEVICE_ID},
    )
    config_entry.add_to_hass(hass)

    with patch("custom_components.thermex_api.hub.DEFAULT_PORT", 1):
        assert not await hass.config_entries.async_setup(config_entry.entry_id)

    assert config_entry.state is ConfigEntryState.SETUP_RETRY


# --- The remote control, as recorded from the real hood (Notify on the wire) ----------------
#
# The real hood sends one Notify per button press: {"Notify": "fan", "Data": {"Fan": {...}}},
# with the Notify name in lower case and only the section that changed. Off is reported
# as speed 0 / brightness 0.


async def remote(hood: FakeHood, name: str, data: dict | None) -> None:
    """Send a Notify exactly like the real hood does, and remember it in the hood's state."""
    if data:
        for section, values in data.items():
            if isinstance(values, dict) and section in hood.state:
                hood.state[section].update(values)
    for ws in hood.sockets:
        if not ws.closed:
            await ws.send_json({"Notify": name, "Data": data})


def fan_press(hood: FakeHood, on: int, speed: int):
    return remote(hood, "fan", {"Fan": {"fanonoff": on, "fanspeed": speed}})


def light_press(hood: FakeHood, on: int, brightness: int):
    return remote(hood, "light", {"Light": {"lightonoff": on, "lightbrightness": brightness}})


# The hood's own fan sequence from the log: on starts at boost, then down and up through the levels.
FAN_STEPS = [
    (1, 4, "boost", 100), (1, 3, "high", 75), (1, 2, "medium", 50), (1, 1, "low", 25),
    (1, 2, "medium", 50), (1, 3, "high", 75), (1, 4, "boost", 100),
]


async def test_every_fan_step_on_the_remote_is_followed(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")

    for on, speed, preset, percentage in FAN_STEPS:
        await fan_press(hood, on, speed)
        await settle(hass, 0.05)
        fan = hass.states.get(fan_id)
        assert (fan.state, fan.attributes["preset_mode"], fan.attributes["percentage"]) == (
            STATE_ON, preset, percentage,
        )

    await fan_press(hood, 0, 0)
    await settle(hass, 0.05)
    fan = hass.states.get(fan_id)
    assert fan.state == STATE_OFF
    assert fan.attributes["preset_mode"] is None


async def test_the_light_cycle_on_the_remote_is_followed(hass, entry, hood):
    light_id = entity_id(hass, "light", "light")

    for percent in (100, 75, 50, 25):
        await light_press(hood, 1, percent)
        await settle(hass, 0.05)
        light = hass.states.get(light_id)
        assert light.state == STATE_ON
        assert light.attributes["brightness"] == round(percent * 255 / 100)

    await light_press(hood, 0, 0)
    await settle(hass, 0.05)
    assert hass.states.get(light_id).state == STATE_OFF


async def test_a_burst_of_presses_ends_in_the_last_state(hass, entry, hood):
    """The remote can send several Notify within milliseconds (seen at 75 -> 50 in 10 ms)."""
    for percent in (100, 75, 50, 25):
        await light_press(hood, 1, percent)
    await settle(hass)

    light = hass.states.get(entity_id(hass, "light", "light"))
    assert light.attributes["brightness"] == round(25 * 255 / 100)


async def test_a_notify_for_one_section_leaves_the_others_alone(hass, entry, hood):
    await fan_press(hood, 1, 2)
    await light_press(hood, 1, 50)
    await settle(hass)

    await light_press(hood, 0, 0)
    await settle(hass)

    assert hass.states.get(entity_id(hass, "fan", "fan")).state == STATE_ON
    assert hass.states.get(entity_id(hass, "light", "light")).state == STATE_OFF


async def test_the_light_returns_to_the_level_the_remote_left_it_at(hass, entry, hood):
    light_id = entity_id(hass, "light", "light")
    await light_press(hood, 1, 25)
    await light_press(hood, 0, 0)
    await settle(hass)

    await hass.services.async_call("light", "turn_on", {"entity_id": light_id}, blocking=True)
    await settle(hass)

    assert hood.updates[-1]["Light"] == {"lightonoff": 1, "lightbrightness": 25}
    assert hass.states.get(light_id).state == STATE_ON


async def test_the_remote_overrides_what_home_assistant_just_set(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    await hass.services.async_call(
        "fan", "set_preset_mode", {"entity_id": fan_id, "preset_mode": "low"}, blocking=True
    )
    await settle(hass)
    assert hass.states.get(fan_id).attributes["preset_mode"] == "low"

    await fan_press(hood, 1, 4)
    await settle(hass)

    assert hass.states.get(fan_id).attributes["preset_mode"] == "boost"


async def test_the_decolight_follows_the_remote(hass, entry, hood):
    deco_id = entity_id(hass, "light", "decolight")

    await remote(hood, "decolight", {"Decolight": {
        "decolightonoff": 1, "decolightbrightness": 100,
        "decolightr": 255, "decolightg": 0, "decolightb": 0,
    }})
    await settle(hass)
    deco = hass.states.get(deco_id)
    assert deco.state == STATE_ON
    assert deco.attributes["hs_color"] == (0.0, 100.0)

    await remote(hood, "decolight", {"Decolight": {
        "decolightonoff": 0, "decolightbrightness": 0,
        "decolightr": 0, "decolightg": 0, "decolightb": 0,
    }})
    await settle(hass)
    assert hass.states.get(deco_id).state == STATE_OFF


@pytest.mark.parametrize("name,data", [
    ("fan", None),
    ("fan", {}),
    ("fan", {"Fan": "nonsense"}),
    ("fan", {"Fan": {"fanonoff": "x", "fanspeed": "y"}}),
    ("mystery", {"Mystery": {"a": 1}}),
])
async def test_odd_notifications_do_not_disturb_the_state(hass, entry, hood, name, data):
    fan_id = entity_id(hass, "fan", "fan")
    await fan_press(hood, 1, 2)
    await settle(hass)

    await remote(hood, name, data)
    await settle(hass)

    fan = hass.states.get(fan_id)
    assert fan.state == STATE_ON
    assert fan.attributes["preset_mode"] == "medium"


async def test_notifications_arrive_after_a_reconnect(hass, entry, hood):
    """After the hood drops us the integration reconnects, and the remote works again."""
    fan_id = entity_id(hass, "fan", "fan")
    with patch("custom_components.thermex_api.hub.MIN_CONNECTION_LIFETIME_PAUSE", 0):
        for ws in list(hood.sockets):
            await ws.close()
        await settle(hass, 0.3)

    for _ in range(60):
        await asyncio.sleep(0.25)
        await hass.async_block_till_done()
        if hass.states.get(fan_id).state != STATE_UNAVAILABLE and any(
            not ws.closed for ws in hood.sockets
        ):
            break

    await fan_press(hood, 1, 3)
    await settle(hass)

    assert hass.states.get(fan_id).attributes["preset_mode"] == "high"


# --- Extensions: minutes on the action, the new filter sensors ------------------------------


async def test_start_delayed_off_with_minutes_overrides_the_option(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    await fan_press(hood, 1, 2)
    await settle(hass)

    await hass.services.async_call(
        DOMAIN, "start_delayed_off", {"entity_id": fan_id, "minutes": 3}, blocking=True
    )
    await settle(hass)

    attrs = hass.states.get(fan_id).attributes
    assert attrs["delayed_off_active"] is True
    assert attrs["delayed_off_remaining"] == 3
    assert attrs["delayed_off_delay"] == 3  # this run's, not the option's 5


async def test_start_delayed_off_without_minutes_uses_the_option(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    await fan_press(hood, 1, 2)
    await settle(hass)

    await hass.services.async_call(DOMAIN, "start_delayed_off", {"entity_id": fan_id}, blocking=True)
    await settle(hass)

    assert hass.states.get(fan_id).attributes["delayed_off_remaining"] == 5


@pytest.mark.parametrize("minutes", [0, 121])
async def test_start_delayed_off_rejects_minutes_outside_the_range(hass, entry, minutes):
    import voluptuous as vol

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, "start_delayed_off",
            {"entity_id": entity_id(hass, "fan", "fan"), "minutes": minutes}, blocking=True,
        )


async def test_the_filter_sensors_count_from_the_reset(hass, entry, hood):
    until = entity_id(hass, "sensor", "hours_until_cleaning")
    days = entity_id(hass, "sensor", "days_since_reset")

    # a fresh installation: no hours used, and no reset date until the fan has run or been reset
    assert float(hass.states.get(until).state) == 30.0
    assert hass.states.get(days).state == "unknown"

    await hass.services.async_call(
        DOMAIN, "reset_runtime", {"entity_id": entity_id(hass, "fan", "fan")}, blocking=True
    )
    await settle(hass)

    assert float(hass.states.get(until).state) == 30.0
    assert hass.states.get(days).state == "0"


async def test_switching_the_decolight_off_removes_its_entity(hass, entry, hood):
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("light", DOMAIN, f"{DEVICE_ID}_decolight")  # it was added

    hass.config_entries.async_update_entry(entry, options={**entry.options, "enable_decolight": False})
    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)

    assert registry.async_get_entity_id("light", DOMAIN, f"{DEVICE_ID}_decolight") is None
    assert registry.async_get_entity_id("light", DOMAIN, f"{DEVICE_ID}_light")  # the main light stays


async def test_the_cancel_button_stops_a_delayed_turn_off(hass, entry, hood):
    fan = entity_id(hass, "fan", "fan")
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)
    await hass.services.async_call(DOMAIN, "start_delayed_off", {"entity_id": fan, "minutes": 5}, blocking=True)
    assert hass.states.get(fan).attributes["delayed_off_active"] is True

    await hass.services.async_call(
        "button", "press",
        {"entity_id": entity_id(hass, "button", "cancel_delayed_off")}, blocking=True,
    )

    assert hass.states.get(fan).attributes["delayed_off_active"] is False
    assert hass.states.get(fan).state == STATE_ON  # the fan itself keeps running


async def test_the_reset_button_needs_two_presses(hass, entry, hood):
    button = entity_id(hass, "button", "reset_runtime")
    days = entity_id(hass, "sensor", "days_since_reset")
    assert hass.states.get(days).state == "unknown"

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    await settle(hass)

    assert err.value.translation_key == "confirm_reset_runtime"
    assert "10" in str(err.value)  # the message names the time to confirm in
    assert hass.states.get(days).state == "unknown"  # nothing was reset

    await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
    await settle(hass)

    assert hass.states.get(days).state == "0"  # the second press reset


async def test_the_reset_action_resets_at_once_for_automations(hass, entry, hood):
    days = entity_id(hass, "sensor", "days_since_reset")

    await hass.services.async_call(
        DOMAIN, "reset_runtime", {"entity_id": entity_id(hass, "fan", "fan")}, blocking=True
    )
    await settle(hass)

    assert hass.states.get(days).state == "0"


async def test_the_sensors_use_the_alert_hours_from_the_options(hass, entry, hood):
    # the options flow reloads the entry when they change; do the same here
    hass.config_entries.async_update_entry(entry, options={**entry.options, "fan_alert_hours": 12})
    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)

    assert float(hass.states.get(entity_id(hass, "sensor", "hours_until_cleaning")).state) == 12.0


# --- Reloads, a rejected password, the running time ------------------------------------------


async def wait_for(hass, condition, seconds: float = 15.0) -> None:
    """Let the event loop run until `condition()` holds (instead of sleeping a fixed time)."""
    async with asyncio.timeout(seconds):
        while not condition():
            await asyncio.sleep(0.05)
            await hass.async_block_till_done()


async def test_a_delayed_turn_off_survives_a_reload(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)
    await hass.services.async_call(
        DOMAIN, "start_delayed_off", {"entity_id": fan_id, "minutes": 5}, blocking=True
    )

    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)

    attributes = hass.states.get(fan_id).attributes
    assert attributes["delayed_off_active"] is True  # picked up again from storage
    assert 1 <= attributes["delayed_off_remaining"] <= 5


async def test_a_delayed_turn_off_is_dropped_if_the_fan_was_switched_off_meanwhile(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)
    await hass.services.async_call(
        DOMAIN, "start_delayed_off", {"entity_id": fan_id, "minutes": 5}, blocking=True
    )
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    hood.state["Fan"].update({"fanonoff": 0, "fanspeed": 0})  # the remote, while we were away
    assert await hass.config_entries.async_setup(entry.entry_id)
    await settle(hass)

    attributes = hass.states.get(fan_id).attributes
    assert hass.states.get(fan_id).state == STATE_OFF
    assert attributes["delayed_off_active"] is False


async def test_a_turn_off_missed_during_a_restart_is_carried_out_afterwards(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    hood.state["Fan"].update({"fanonoff": 1, "fanspeed": 2})
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)
    # As if Home Assistant had been down when the turn-off came due, 7 minutes ago
    runtime = entry.runtime_data.runtime_manager
    runtime.set_delayed_off(dt_util.utcnow() - timedelta(minutes=7))
    await runtime.save()

    await hass.config_entries.async_reload(entry.entry_id)
    await wait_for(hass, lambda: hood.state["Fan"]["fanonoff"] == 0)
    await settle(hass)

    assert hass.states.get(fan_id).state == STATE_OFF
    assert hass.states.get(fan_id).attributes["delayed_off_active"] is False


async def test_the_running_time_is_kept_over_a_reload_and_counted_again_afterwards(hass, entry, hood):
    class Clock:
        t = 1_000_000.0

        def __call__(self):
            return Clock.t

    hours = entity_id(hass, "sensor", "runtime_hours")
    with patch("custom_components.thermex_api.runtime_manager.monotonic", Clock()):
        await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
        await settle(hass)
        Clock.t += 3600.0
        await hass.config_entries.async_reload(entry.entry_id)  # one hour of running
        await settle(hass)

        assert float(hass.states.get(hours).state) == 1.0
        Clock.t += 1800.0  # half an hour more, the fan is still running after the reload
        await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})  # any message refreshes the sensors
        await settle(hass)
        assert float(hass.states.get(hours).state) == 1.5


async def test_a_password_the_hood_rejects_asks_for_a_new_one(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    hood.password = "changed in the app"
    with patch("custom_components.thermex_api.hub.MIN_CONNECTION_LIFETIME_PAUSE", 0):
        for ws in list(hood.sockets):
            await ws.close()

        await wait_for(hass, lambda: any(
            flow["context"]["source"] == "reauth"
            for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        ))

    (flow,) = [
        f for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        if f["context"]["source"] == "reauth"
    ]
    assert hass.states.get(fan_id).state == STATE_UNAVAILABLE

    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"api_key": "changed in the app"})
    await hass.async_block_till_done()

    assert result["reason"] == "reauth_successful"
    await wait_for(hass, lambda: hass.states.get(fan_id).state != STATE_UNAVAILABLE)
    assert entry.data["api_key"] == "changed in the app"


# --- A hood that cannot be reached, and one that hangs up ----------------------------------


def unreachable_entry(hass, **kwargs):
    config_entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=DEVICE_ID,
        data={"host": "127.0.0.1", "api_key": PASSWORD, "device_id": DEVICE_ID},
        **kwargs,
    )
    config_entry.add_to_hass(hass)
    return config_entry


def offline_issues(hass):
    return [issue_id for (domain, issue_id) in ir.async_get(hass).issues if domain == DOMAIN]


async def an_hour_passes(hass):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=OFFLINE_ISSUE_DELAY + 1))
    await hass.async_block_till_done()


async def test_diagnostics_work_while_the_hood_is_unreachable(hass, socket_enabled, enable_custom_integrations):
    config_entry = unreachable_entry(hass)
    with patch("custom_components.thermex_api.hub.DEFAULT_PORT", 1):
        await hass.config_entries.async_setup(config_entry.entry_id)

        result = await async_get_config_entry_diagnostics(hass, config_entry)

    assert result["entry_state"] == "setup_retry"
    assert result["reason"]
    assert result["data"]["api_key"] == "**REDACTED**"
    assert "127.0.0.1" not in str(result) and PASSWORD not in str(result)
    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_a_hood_unreachable_at_startup_raises_the_repair_until_it_answers(
    hass, hood, enable_custom_integrations
):
    config_entry = unreachable_entry(hass)
    with patch("custom_components.thermex_api.hub.DEFAULT_PORT", 1):
        await hass.config_entries.async_setup(config_entry.entry_id)
        assert offline_issues(hass) == []

        await an_hour_passes(hass)
        assert offline_issues(hass) == [f"hood_offline_{config_entry.entry_id}"]

    assert await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert offline_issues(hass) == []
    await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize("action", ["disable", "remove"])
@pytest.mark.parametrize("raised", [False, True])
async def test_giving_up_on_an_unreachable_hood_leaves_no_repair(
    hass, socket_enabled, enable_custom_integrations, action, raised
):
    config_entry = unreachable_entry(hass)
    with patch("custom_components.thermex_api.hub.DEFAULT_PORT", 1):
        await hass.config_entries.async_setup(config_entry.entry_id)
        if raised:
            await an_hour_passes(hass)
            assert offline_issues(hass)

        if action == "disable":
            await hass.config_entries.async_set_disabled_by(
                config_entry.entry_id, ConfigEntryDisabler.USER
            )
        else:
            await hass.config_entries.async_remove(config_entry.entry_id)
        await hass.async_block_till_done()
        await an_hour_passes(hass)

    assert offline_issues(hass) == []


async def test_deleting_the_entry_removes_the_stored_filter_time(hass, entry, hood, hass_storage):
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=RUNTIME_SAVE_DELAY + 1))
    await hass.async_block_till_done()
    key = f"{DOMAIN}_{entry.entry_id}_runtime.json"
    assert key in hass_storage

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    assert key not in hass_storage


@pytest.mark.parametrize("heartbeat", [30, 0.1])  # the second: the watchdog ticks in the pause
async def test_a_hood_that_hangs_up_right_after_login_is_left_alone_quietly(
    hass, socket_enabled, enable_custom_integrations, caplog, heartbeat
):
    logins = []

    async def hang_up(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type == WSMsgType.TEXT and json.loads(msg.data)["Request"] == "Authenticate":
                logins.append(request)
                await ws.send_json({"Response": "Authenticate", "Status": 200})
                await asyncio.sleep(0.05)
                await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/api", hang_up)
    server = TestServer(app)
    await server.start_server()
    hub = ThermexHub(hass, "127.0.0.1", PASSWORD, "hang_up")
    hub._heartbeat_interval = heartbeat
    with patch("custom_components.thermex_api.hub.DEFAULT_PORT", server.port):
        await asyncio.wait_for(hub.connect(), timeout=3)  # it used to wait 10 s for itself
        await settle(hass, 1)
    await hub.close()
    await server.close()

    assert len(logins) == 1  # the next attempt waits for the pause
    assert [r.getMessage() for r in caplog.records
            if r.levelno >= logging.WARNING and r.name.startswith("custom_components")
            and "lost" not in r.getMessage()] == []


async def test_the_repair_follows_a_new_address(hass, socket_enabled, enable_custom_integrations):
    config_entry = unreachable_entry(hass)
    with patch("custom_components.thermex_api.hub.DEFAULT_PORT", 1):
        await hass.config_entries.async_setup(config_entry.entry_id)
        hass.config_entries.async_update_entry(
            config_entry, data={**config_entry.data, "host": "localhost"}
        )
        await hass.config_entries.async_reload(config_entry.entry_id)
        await an_hour_passes(hass)

        (issue,) = [i for (d, _), i in ir.async_get(hass).issues.items() if d == DOMAIN]
        assert issue.translation_placeholders == {"host": "localhost"}
    await hass.config_entries.async_remove(config_entry.entry_id)


# --- What the lights remember --------------------------------------------------------------


async def test_the_lights_keep_brightness_and_colour_across_a_reload(hass, entry, hood):
    light_id = entity_id(hass, "light", "light")
    deco_id = entity_id(hass, "light", "decolight")
    await hass.services.async_call("light", "turn_on", {"entity_id": light_id, "brightness": 128}, blocking=True)
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": deco_id, "brightness": 51, "rgb_color": [0, 0, 255]}, blocking=True
    )
    await settle(hass)
    for lit in (light_id, deco_id):
        await hass.services.async_call("light", "turn_off", {"entity_id": lit}, blocking=True)
    await settle(hass)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    for lit in (light_id, deco_id):
        await hass.services.async_call("light", "turn_on", {"entity_id": lit}, blocking=True)
    await settle(hass)

    assert hood.updates[-2]["Light"]["lightbrightness"] == 50
    deco = hood.updates[-1]["Decolight"]
    assert deco["decolightbrightness"] == 20
    assert (deco["decolightr"], deco["decolightg"], deco["decolightb"]) == (0, 0, 255)


@pytest.mark.parametrize("stored", [{}, {"brightness": "high", "hs_color": [1]}, {"brightness": 999}])
async def test_unusable_stored_light_values_are_ignored(hass, hood, enable_custom_integrations, stored):
    registry = er.async_get(hass)
    deco_id = registry.async_get_or_create(
        "light", DOMAIN, f"{DEVICE_ID}_decolight", suggested_object_id="deco"
    ).entity_id
    mock_restore_cache_with_extra_data(hass, [(State(deco_id, STATE_OFF), stored)])
    config_entry = MockConfigEntry(
        domain=DOMAIN, version=2, unique_id=DEVICE_ID,
        data={"host": "127.0.0.1", "api_key": PASSWORD, "device_id": DEVICE_ID},
        options={"enable_decolight": True},
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    await hass.services.async_call("light", "turn_on", {"entity_id": deco_id}, blocking=True)
    await settle(hass)

    deco = hood.updates[-1]["Decolight"]
    assert deco["decolightbrightness"] == 80  # the defaults: 80 % white
    assert (deco["decolightr"], deco["decolightg"], deco["decolightb"]) == (255, 255, 255)
    await hass.config_entries.async_unload(config_entry.entry_id)


# --- Panel findings: hang-ups, dead sockets, offline actions --------------------------------


async def hanging_up_server(delay: float):
    """A hood that accepts the login and then closes the connection."""
    async def hang_up(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            if msg.type == WSMsgType.TEXT and json.loads(msg.data)["Request"] == "Authenticate":
                await ws.send_json({"Response": "Authenticate", "Status": 200})
                if delay:
                    await asyncio.sleep(delay)
                await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/api", hang_up)
    server = TestServer(app)
    await server.start_server()
    return server


@pytest.mark.parametrize("delay", [0, 0.002, 0.05])
async def test_setup_ends_whenever_the_hood_hangs_up(
    hass, socket_enabled, enable_custom_integrations, delay
):
    server = await hanging_up_server(delay)
    config_entry = unreachable_entry(hass)
    with patch("custom_components.thermex_api.hub.DEFAULT_PORT", server.port):
        await asyncio.wait_for(hass.config_entries.async_setup(config_entry.entry_id), timeout=8)

    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    await hass.config_entries.async_remove(config_entry.entry_id)
    await server.close()


async def test_closing_a_dead_socket_leaves_its_replacement_alone(hass):
    hub = ThermexHub(hass, "127.0.0.1", PASSWORD, "dead")
    replacement = MagicMock(closed=False)

    async def slow_close():
        hub._ws = replacement  # the receive loop reconnected while we waited

    hub._ws = MagicMock(close=slow_close)

    await hub._close_connection()

    assert hub._ws is replacement


async def go_offline(hass, hood):
    patcher = patch("custom_components.thermex_api.hub.DEFAULT_PORT", 1)
    patcher.start()
    for ws in list(hood.sockets):
        await ws.close()
    await settle(hass, 0.5)
    return patcher


async def test_reset_and_cancel_work_while_the_hood_is_offline(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)
    await hass.services.async_call(DOMAIN, "start_delayed_off", {"entity_id": fan_id}, blocking=True)
    runtime = entry.runtime_data.runtime_manager
    patcher = await go_offline(hass, hood)
    try:
        assert hass.states.get(fan_id).state == STATE_UNAVAILABLE
        before = runtime.get_last_reset()

        await hass.services.async_call(DOMAIN, "cancel_delayed_off", {"entity_id": fan_id}, blocking=True)
        await hass.services.async_call(DOMAIN, "reset_runtime", {"entity_id": fan_id}, blocking=True)

        assert not entry.runtime_data.coordinator.delayed_off.active
        assert runtime.get_last_reset() != before
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(DOMAIN, "start_delayed_off", {"entity_id": fan_id}, blocking=True)
        assert err.value.translation_key == "cannot_connect"
    finally:
        patcher.stop()


@pytest.mark.parametrize("target", ["device", "all"])
async def test_actions_accept_a_device_or_all(hass, entry, target):
    device_id = er.async_get(hass).async_get(entity_id(hass, "fan", "fan")).device_id
    data = {"device_id": device_id} if target == "device" else {"entity_id": "all"}
    before = entry.runtime_data.runtime_manager.get_last_reset()

    await hass.services.async_call(DOMAIN, "reset_runtime", data, blocking=True)

    assert entry.runtime_data.runtime_manager.get_last_reset() != before


async def test_an_action_aimed_at_nothing_of_ours_is_an_error(hass, entry):
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "reset_runtime", {"entity_id": "fan.other"}, blocking=True)


async def test_an_action_for_an_entry_that_is_not_loaded_is_an_error(hass, entry):
    fan_id = entity_id(hass, "fan", "fan")
    assert await hass.config_entries.async_unload(entry.entry_id)

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(DOMAIN, "reset_runtime", {"entity_id": fan_id}, blocking=True)


# --- Panel findings from the automation experts --------------------------------------------


async def run_on_at(hass, hood, speed: int) -> str:
    """The fan runs at `speed` with a delayed turn-off pending."""
    fan_id = entity_id(hass, "fan", "fan")
    await fan_press(hood, 1, speed)
    await settle(hass)
    await hass.services.async_call(DOMAIN, "start_delayed_off", {"entity_id": fan_id}, blocking=True)
    return fan_id


@pytest.mark.parametrize(("service", "data", "kept"), [
    ("set_preset_mode", {"preset_mode": "high"}, False),
    ("set_preset_mode", {"preset_mode": "medium"}, False),
    ("turn_on", {}, False),
    ("set_preset_mode", {"preset_mode": "low"}, True),
])
async def test_using_the_fan_again_from_home_assistant(hass, entry, hood, service, data, kept):
    fan_id = await run_on_at(hass, hood, 2)

    await hass.services.async_call("fan", service, {"entity_id": fan_id, **data}, blocking=True)
    await settle(hass)

    assert hass.states.get(fan_id).attributes["delayed_off_active"] is kept


@pytest.mark.parametrize(("speed", "kept"), [(4, False), (1, True), (2, True)])
async def test_using_the_remote_during_a_run_on(hass, entry, hood, speed, kept):
    fan_id = await run_on_at(hass, hood, 2)

    await fan_press(hood, 1, speed)
    await settle(hass)

    assert hass.states.get(fan_id).attributes["delayed_off_active"] is kept


async def test_a_reconnect_does_not_show_the_state_from_before(hass, entry, hood):
    fan_id = entity_id(hass, "fan", "fan")
    light_id = entity_id(hass, "light", "light")
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 3})
    await hood.notify("Light", {"lightonoff": 1, "lightbrightness": 50})
    await settle(hass)
    seen = {fan_id: [], light_id: []}

    @callback
    def record(event):
        state = event.data["new_state"].state
        if not seen[event.data["entity_id"]] or seen[event.data["entity_id"]][-1] != state:
            seen[event.data["entity_id"]].append(state)

    unsubscribe = async_track_state_change_event(hass, list(seen), record)
    hood.state["Fan"].update({"fanonoff": 0, "fanspeed": 0})  # it lost power meanwhile
    hood.state["Light"].update({"lightonoff": 0, "lightbrightness": 0})
    with patch("custom_components.thermex_api.hub.MIN_CONNECTION_LIFETIME_PAUSE", 0):
        for ws in list(hood.sockets):
            await ws.close()
        await settle(hass, 0.3)
    for _ in range(60):
        await asyncio.sleep(0.25)
        await hass.async_block_till_done()
        if hass.states.get(light_id).state == STATE_OFF:
            break
    unsubscribe()

    assert seen == {fan_id: [STATE_UNAVAILABLE, STATE_OFF], light_id: [STATE_UNAVAILABLE, STATE_OFF]}


async def test_extending_a_timer_never_shows_no_timer(hass, entry, hood):
    fan_id = await run_on_at(hass, hood, 2)
    timer_id = entity_id(hass, "sensor", "delayed_turn_off_time")
    states = []
    unsubscribe = async_track_state_change_event(
        hass, [timer_id], callback(lambda event: states.append(event.data["new_state"].state))
    )

    await hass.services.async_call(
        DOMAIN, "start_delayed_off", {"entity_id": fan_id, "minutes": 30}, blocking=True
    )
    await settle(hass)
    unsubscribe()

    assert len(states) == 1 and states[0] != "unknown"


async def test_an_announcement_is_checked_against_the_live_connection(hass, entry, hood):
    mac = "aa:bb:cc:dd:ee:ff"
    hass.config_entries.async_update_entry(entry, data={**entry.data, "mac": mac})
    await settle(hass, 1)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "dhcp"},
        data=DhcpServiceInfo(ip="192.168.1.77", hostname="thermex-esp", macaddress="aabbccddeeff"),
    )

    assert result["reason"] == "already_configured"
    assert entry.data["host"] == "127.0.0.1"


# --- Filter time while the hood is away -----------------------------------------------------


async def test_the_filter_sensors_stay_while_the_hood_is_gone(hass, entry, hood):
    hours = entity_id(hass, "sensor", "runtime_hours")
    alert = entity_id(hass, "binary_sensor", "threshold_alert")
    with patch("custom_components.thermex_api.hub.DEFAULT_PORT", 1):
        for ws in list(hood.sockets):
            await ws.close()
        await settle(hass, 1)

        assert hass.states.get(entity_id(hass, "fan", "fan")).state == "unavailable"
        assert hass.states.get(hours).state == "0.0"
        assert hass.states.get(alert).state == "off"

        # The days run out while nothing is heard from the hood
        entry.runtime_data.runtime_manager._data["last_reset"] = (
            dt_util.utcnow() - timedelta(days=400)
        ).isoformat()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=1, seconds=1))
        await hass.async_block_till_done()

        assert hass.states.get(alert).state == "on"


async def test_the_filter_time_can_be_reset_when_the_hood_was_never_reached(
    hass, entry, hood, hass_storage
):
    fan_id = entity_id(hass, "fan", "fan")
    key = f"{DOMAIN}_{entry.entry_id}_runtime.json"
    entry.runtime_data.runtime_manager._data["runtime_hours"] = 12.0
    with patch("custom_components.thermex_api.hub.DEFAULT_PORT", 1):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert hass_storage[key]["data"]["runtime_hours"] == 12.0

        await hass.services.async_call(DOMAIN, "reset_runtime", {"entity_id": fan_id}, blocking=True)

        assert hass_storage[key]["data"]["runtime_hours"] == 0.0
        assert hass_storage[key]["data"]["last_reset"]
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN, "cancel_delayed_off", {"entity_id": fan_id}, blocking=True
            )
        await hass.config_entries.async_unload(entry.entry_id)


async def test_stopping_home_assistant_closes_the_connection_quietly(hass, entry, hood, caplog):
    fan_id = entity_id(hass, "fan", "fan")
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await settle(hass, 0.5)

    assert all(ws.closed for ws in hood.sockets)
    assert hass.states.get(fan_id).state == STATE_ON  # no "unavailable" for automations to act on
    assert [r.getMessage() for r in caplog.records
            if r.levelno >= logging.WARNING and r.name.startswith("custom_components")] == []


async def test_diagnostics_of_a_loaded_hood_show_how_it_is_set_up(hass, entry, hood):
    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["version"] == "2.1"
    assert result["data"]["api_key"] == "**REDACTED**"
    assert result["options"] == dict(entry.options)
    assert PASSWORD not in str(result) and "127.0.0.1" not in str(result)


async def test_the_filter_time_sensor_of_version_2_is_removed(hass, entry, hood):
    registry = er.async_get(hass)
    old = registry.async_get_or_create(
        "sensor", DOMAIN, f"{DEVICE_ID}_filter_time", config_entry=entry
    )

    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)

    assert registry.async_get(old.entity_id) is None


async def test_a_filter_file_that_cannot_be_read_is_not_overwritten(hass, entry, hood, hass_storage):
    key = f"{DOMAIN}_{entry.entry_id}_runtime.json"
    entry.runtime_data.runtime_manager._data["runtime_hours"] = 12.0
    await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[key]["data"]["runtime_hours"] == 12.0

    with patch(
        "homeassistant.helpers.storage.Store.async_load", side_effect=OSError("disk trouble")
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert hass_storage[key]["data"]["runtime_hours"] == 12.0
    assert offline_issues(hass) == []  # not the hood's fault

    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data.runtime_manager.get_runtime_hours() == 12.0


@pytest.mark.parametrize(("lived", "level"), [(3600, logging.WARNING), (0, logging.DEBUG)])
async def test_a_loss_after_a_steady_connection_is_warned_about(
    hass, entry, hood, caplog, lived, level
):
    hub = entry.runtime_data.hub
    hub._quick_closes = 10  # a bout of quick closes made the log quiet
    hub._connected_at = asyncio.get_running_loop().time() - lived
    caplog.set_level(logging.DEBUG, logger="custom_components.thermex_api")

    await hub._reconnect_dead_connection("silence")

    assert [r.levelno for r in caplog.records if "lost: silence" in r.getMessage()] == [level]


async def test_a_burst_of_changes_is_written_once(hass, entry, hood):
    store = entry.runtime_data.runtime_manager._store
    # A short, real delay: each change pushes the write back on the real clock
    with (
        patch("custom_components.thermex_api.runtime_manager.RUNTIME_SAVE_DELAY", 0.5),
        patch.object(store, "_async_write_data", wraps=store._async_write_data) as write,
    ):
        for n in range(20):
            await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 1 + n % 4})
        await settle(hass)
        assert write.call_count == 0

        await settle(hass, 1.0)
        assert write.call_count == 1


async def test_a_pending_write_does_not_bring_back_a_removed_filter_file(
    hass, entry, hood, hass_storage
):
    key = f"{DOMAIN}_{entry.entry_id}_runtime.json"
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)

    await hass.config_entries.async_remove(entry.entry_id)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=RUNTIME_SAVE_DELAY + 1))
    await hass.async_block_till_done()

    assert key not in hass_storage


async def test_a_long_message_is_cut_in_the_diagnostics(hass, entry, hood):
    await hood.sockets[-1].send_json({"Notify": "x", "Data": {}, "pad": "A" * 50_000})
    await settle(hass)

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    assert max(len(text) for text in diagnostics["recent_messages"]) == MAX_KEPT_MESSAGE


async def test_an_oversized_message_drops_the_connection(hass, entry, hood):
    await hood.sockets[-1].send_str("A" * (MAX_MESSAGE_SIZE + 1))
    await settle(hass)

    hub = entry.runtime_data.hub
    assert not hub.available
    assert "exceeds" in hub.last_error


@pytest.mark.parametrize("response", ["Status", "Update"])
async def test_a_session_the_hood_no_longer_accepts_logs_in_again(hass, entry, hood, response):
    hub = entry.runtime_data.hub
    first = hood.sockets[-1]
    with patch("custom_components.thermex_api.hub.MIN_CONNECTION_LIFETIME", 0):
        await first.send_json({"Response": response, "Status": 401})
        await settle(hass, 0.5)

    assert first.closed
    assert hood.sockets[-1] is not first
    assert hub.available
    assert "401" in hub.last_error


# --- The device page, and forms that are shown again -------------------------------------------


def hood_device(hass, entry):
    [device] = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device


async def test_no_firmware_version_is_shown_and_an_old_one_is_removed(hass, entry, hood):
    device = hood_device(hass, entry)
    assert device.sw_version is None
    dr.async_get(hass).async_update_device(device.id, sw_version="1.1")  # as 3.7 left it

    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)

    assert hood_device(hass, entry).sw_version is None


async def test_the_mac_address_is_on_the_device_only_while_it_is_known(hass, entry, hood):
    mac = "aa:bb:cc:dd:ee:ff"
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_MAC: mac})
    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    assert hood_device(hass, entry).connections == {(dr.CONNECTION_NETWORK_MAC, mac)}

    data = {key: value for key, value in entry.data.items() if key != CONF_MAC}
    hass.config_entries.async_update_entry(entry, data=data)  # as Reconfigure does
    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)

    assert hood_device(hass, entry).connections == set()


def suggested(result) -> dict:
    return {
        str(key): key.description["suggested_value"]
        for key in result["data_schema"].schema
        if key.description and "suggested_value" in key.description
    }


@pytest.mark.parametrize(
    ("error", "kept"),
    [
        ("cannot_connect", {"host": "10.0.0.9", "api_key": "typed", "enable_decolight": True}),
        ("invalid_auth", {"host": "10.0.0.9", "enable_decolight": True}),
    ],
)
async def test_the_setup_form_keeps_what_was_typed(hass, enable_custom_integrations, error, kept):
    typed = {"host": "10.0.0.9", "api_key": "typed", "enable_decolight": True}
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    with patch(
        "custom_components.thermex_api.config_flow._async_validate_connection", return_value=error
    ):
        result = await hass.config_entries.flow.async_configure(flow["flow_id"], typed)

    assert result["errors"] == {"base": error}
    assert suggested(result) == kept


# --- How a delayed turn-off ends ----------------------------------------------------------------


def outcome(hass) -> str | None:
    return hass.states.get(entity_id(hass, "event", "delayed_off_result")).attributes.get("event_type")


async def start_timer(hass, hood, minutes: int = 5) -> str:
    fan_id = entity_id(hass, "fan", "fan")
    hood.state["Fan"].update({"fanonoff": 1, "fanspeed": 2})
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 2})
    await settle(hass)
    await hass.services.async_call(
        DOMAIN, "start_delayed_off", {"entity_id": fan_id, "minutes": minutes}, blocking=True
    )
    return fan_id


async def test_the_timer_turning_the_fan_off_is_reported_as_finished(hass, entry, hood):
    await start_timer(hass, hood)
    assert outcome(hass) is None

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await settle(hass)

    assert hood.state["Fan"]["fanonoff"] == 0
    assert outcome(hass) == "finished"  # not "cancelled" by our own "off" coming back


@pytest.mark.parametrize("how", ["action", "remote off", "turned up"])
async def test_a_cancelled_turn_off_is_reported(hass, entry, hood, how):
    fan_id = await start_timer(hass, hood)

    if how == "action":
        await hass.services.async_call(DOMAIN, "cancel_delayed_off", {"entity_id": fan_id}, blocking=True)
    elif how == "remote off":
        await hood.notify("Fan", {"fanonoff": 0, "fanspeed": 0})
    else:
        await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 4})
    await settle(hass)

    assert outcome(hass) == "cancelled"


async def test_a_turn_off_missed_for_too_long_is_reported_as_failed_after_a_restart(hass, entry, hood):
    await start_timer(hass, hood)
    runtime = entry.runtime_data.runtime_manager
    runtime.set_delayed_off(dt_util.utcnow() - timedelta(minutes=40))
    await runtime.save()

    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)

    assert outcome(hass) == "failed"
    assert hood.state["Fan"]["fanonoff"] == 1  # left alone


async def test_the_delay_shown_is_the_running_timers_also_after_a_reload(hass, entry, hood):
    fan_id = await start_timer(hass, hood, minutes=45)
    assert hass.states.get(fan_id).attributes["delayed_off_delay"] == 45

    await hass.config_entries.async_reload(entry.entry_id)
    await settle(hass)
    assert hass.states.get(fan_id).attributes["delayed_off_delay"] == 45

    await hass.services.async_call(DOMAIN, "cancel_delayed_off", {"entity_id": fan_id}, blocking=True)
    await settle(hass)
    assert hass.states.get(fan_id).attributes["delayed_off_delay"] == 5  # the option again


async def test_values_outside_the_hoods_ranges_are_limited(hass, entry, hood, caplog):
    await hood.notify("Light", {"lightonoff": 1, "lightbrightness": 10**400})
    await hood.notify("Fan", {"fanonoff": 1, "fanspeed": 99})
    await settle(hass)

    assert hass.states.get(entity_id(hass, "light", "light")).attributes["brightness"] == 255
    assert hass.states.get(entity_id(hass, "fan", "fan")).attributes["preset_mode"] == "boost"
    assert "Unexpected error" not in caplog.text
