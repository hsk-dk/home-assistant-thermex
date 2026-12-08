"""Discovery: a device named Thermex-ESP appears in DHCP (the real flow in a real Home Assistant)."""
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import SOURCE_DHCP, SOURCE_IGNORE
from homeassistant.const import CONF_DEVICE_ID, CONF_HOST, CONF_MAC
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.thermex_api.config_flow import _resolve
from custom_components.thermex_api.const import DOMAIN

MAC = "441793aabbcc"
FORMATTED = "44:17:93:aa:bb:cc"
COMPONENT = Path(__file__).parent.parent / "custom_components" / DOMAIN


@pytest.fixture(autouse=True)
def _setup(enable_custom_integrations):
    with patch("custom_components.thermex_api.async_setup_entry", return_value=True) as setup:
        yield setup


@pytest.fixture
def connects():
    with patch(
        "custom_components.thermex_api.config_flow._async_validate_connection", return_value=None
    ) as validate:
        yield validate


def seen(ip: str = "10.0.1.203", mac: str = MAC) -> DhcpServiceInfo:
    return DhcpServiceInfo(ip=ip, hostname="thermex-esp", macaddress=mac)


async def discover(hass, info: DhcpServiceInfo):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=info
    )


def existing(hass, host="10.0.1.203", mac=None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="thermex_abc",
        data={CONF_HOST: host, "api_key": "k", CONF_DEVICE_ID: "thermex_abc", **({CONF_MAC: mac} if mac else {})},
    )
    entry.add_to_hass(hass)
    return entry


def test_the_manifest_matches_the_hoods_hostname():
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["dhcp"] == [{"hostname": "thermex-esp*"}]


async def test_a_new_hood_asks_for_the_password_and_is_created(hass, connects):
    result = await discover(hass, seen())

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"
    assert result["description_placeholders"] == {"host": "10.0.1.203"}

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "secret"})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {"enable_decolight": False}
    assert result["title"] == "10.0.1.203"
    assert result["data"][CONF_HOST] == "10.0.1.203"
    assert result["data"]["api_key"] == "secret"
    assert result["data"][CONF_MAC] == FORMATTED
    # A generated id, not one built from the address (which would have underscores)
    assert re.fullmatch(r"thermex_[0-9a-f]{12}", result["data"][CONF_DEVICE_ID])
    connects.assert_awaited_once_with(hass, "10.0.1.203", "secret")


async def test_the_decolight_can_be_chosen_while_adding_a_discovered_hood(hass, connects):
    result = await discover(hass, seen())

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"api_key": "secret", "enable_decolight": True}
    )

    assert result["options"] == {"enable_decolight": True}
    assert "enable_decolight" not in result["data"]


@pytest.mark.parametrize("error", ["invalid_auth", "cannot_connect"])
async def test_a_wrong_password_can_be_corrected(hass, error):
    result = await discover(hass, seen())

    with patch("custom_components.thermex_api.config_flow._async_validate_connection", return_value=error):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "bad"})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    with patch("custom_components.thermex_api.config_flow._async_validate_connection", return_value=None):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "good"})
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_the_same_hood_seen_twice_has_one_flow(hass):
    await discover(hass, seen())

    result = await discover(hass, seen())

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_in_progress"


async def test_a_hood_added_by_hand_learns_its_mac_and_is_not_offered(hass):
    entry = existing(hass)

    result = await discover(hass, seen())

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_MAC] == FORMATTED
    assert entry.data[CONF_HOST] == "10.0.1.203"


@pytest.mark.parametrize("ip", ["8.8.8.8", "127.0.0.1", "169.254.1.5", "224.0.0.1", "0.0.0.0", "fe80::1", "nonsense"])
async def test_an_address_that_cannot_be_a_hood_is_refused(hass, ip):
    entry = existing(hass, host="10.0.1.203", mac=FORMATTED)

    result = await discover(hass, seen(ip=ip))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "invalid_discovery"
    assert entry.data[CONF_HOST] == "10.0.1.203"


@pytest.fixture
def unload():
    with patch("custom_components.thermex_api.async_unload_entry", return_value=True):
        yield


async def loaded(hass, **hub) -> MockConfigEntry:
    """A hood that is set up, with a connection that behaves as asked."""
    entry = existing(hass, mac=FORMATTED)
    await hass.config_entries.async_setup(entry.entry_id)
    entry.runtime_data = MagicMock(
        hub=MagicMock(**{"available": True, "send_request": AsyncMock(return_value={}), **hub})
    )
    return entry


async def test_an_announcement_does_not_move_a_hood_that_still_answers_where_it_is(hass, unload, connects):
    entry = await loaded(hass)

    result = await discover(hass, seen(ip="10.0.1.66"))

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "10.0.1.203"
    connects.assert_not_awaited()


async def test_a_new_address_is_used_only_after_the_user_confirms(hass, _setup, unload, connects):
    entry = existing(hass, mac=FORMATTED)
    hass.config_entries.async_update_entry(entry, title="10.0.1.203")

    result = await discover(hass, seen(ip="10.0.1.77"))

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "moved"
    assert result["description_placeholders"] == {"host": "10.0.1.77", "old_host": "10.0.1.203"}
    assert entry.data[CONF_HOST] == "10.0.1.203"
    connects.assert_not_awaited()  # the password has not left for the new address

    _setup.reset_mock()
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.async_block_till_done()

    assert result["reason"] == "address_updated"
    assert entry.data[CONF_HOST] == "10.0.1.77"
    assert entry.title == "10.0.1.77"
    connects.assert_awaited_once_with(hass, "10.0.1.77", "k")
    _setup.assert_awaited_once()  # loaded with the new address


@pytest.mark.parametrize("failure", [TimeoutError(), ConnectionError()])
async def test_a_connection_that_only_looks_open_does_not_hide_the_new_address(hass, unload, failure):
    await loaded(hass, send_request=AsyncMock(side_effect=failure))

    result = await discover(hass, seen(ip="10.0.1.77"))

    assert result["step_id"] == "moved"


async def test_a_hood_that_is_back_before_the_user_confirms_is_not_moved(hass, unload, connects):
    entry = await loaded(hass, available=False)
    result = await discover(hass, seen(ip="10.0.1.77"))
    entry.runtime_data.hub.available = True

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["reason"] == "old_address_answers"
    assert entry.data[CONF_HOST] == "10.0.1.203"
    connects.assert_not_awaited()


@pytest.mark.parametrize("error", ["invalid_auth", "cannot_connect"])
async def test_a_new_address_that_does_not_accept_the_password_is_not_saved(hass, error):
    entry = existing(hass, mac=FORMATTED)
    result = await discover(hass, seen(ip="10.0.1.77"))

    with patch("custom_components.thermex_api.config_flow._async_validate_connection", return_value=error):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["step_id"] == "moved"
    assert result["errors"] == {"base": error}
    assert entry.data[CONF_HOST] == "10.0.1.203"


async def test_one_false_address_does_not_keep_the_real_one_from_being_shown(hass):
    existing(hass, mac=FORMATTED)

    first = await discover(hass, seen(ip="10.0.1.66"))
    same = await discover(hass, seen(ip="10.0.1.66"))
    second = await discover(hass, seen(ip="10.0.1.77"))

    assert first["step_id"] == second["step_id"] == "moved"
    assert same["reason"] == "already_in_progress"


async def test_an_ignored_new_address_is_not_offered_again(hass):
    existing(hass, mac=FORMATTED)
    MockConfigEntry(
        domain=DOMAIN, unique_id=f"{FORMATTED}_10.0.1.66", source=SOURCE_IGNORE, data={}
    ).add_to_hass(hass)

    result = await discover(hass, seen(ip="10.0.1.66"))

    assert result["reason"] == "already_configured"


async def test_a_card_for_a_removed_hood_does_nothing(hass, unload, connects):
    entry = existing(hass, mac=FORMATTED)
    result = await discover(hass, seen(ip="10.0.1.77"))
    await hass.config_entries.async_remove(entry.entry_id)

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["reason"] == "entry_removed"
    connects.assert_not_awaited()


async def test_an_unchanged_hood_is_not_reloaded(hass):
    entry = existing(hass, host="10.0.1.203", mac=FORMATTED)

    with patch.object(hass.config_entries, "async_schedule_reload") as reload:
        result = await discover(hass, seen())

    assert result["reason"] == "already_configured"
    reload.assert_not_called()
    assert entry.data[CONF_HOST] == "10.0.1.203"


async def test_another_device_on_a_known_address_is_not_taken_for_the_hood(hass, connects):
    """The address of a hood whose MAC we know now belongs to something else."""
    existing(hass, host="10.0.1.203", mac="44:17:93:00:00:01")

    result = await discover(hass, seen(mac="441793000002"))

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "discovery_confirm"


async def test_an_ignored_hood_is_not_offered_again(hass):
    MockConfigEntry(domain=DOMAIN, unique_id=FORMATTED, source=SOURCE_IGNORE, data={}).add_to_hass(hass)

    result = await discover(hass, seen())

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_the_discovery_is_titled_with_the_address(hass):
    await discover(hass, seen())

    (flow,) = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert flow["context"]["title_placeholders"] == {"host": "10.0.1.203"}
    assert flow["context"]["unique_id"] == FORMATTED


def test_every_language_has_the_discovery_texts():
    for path in sorted((COMPONENT / "translations").glob("*.json")):
        config = json.loads(path.read_text(encoding="utf-8"))["config"]

        assert {"title", "description", "data"} <= config["step"]["discovery_confirm"].keys(), path.name
        assert "{host}" in config["step"]["discovery_confirm"]["description"], path.name
        assert "{host}" in config["flow_title"], path.name
        assert config["abort"]["already_in_progress"], path.name


async def test_a_card_finished_after_adding_by_hand_makes_no_second_entry(hass, connects):
    result = await discover(hass, seen())
    existing(hass)

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "secret"})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


@pytest.mark.parametrize("known_mac", [None, FORMATTED])
async def test_a_hood_added_by_host_name_is_not_offered_and_keeps_the_name(hass, known_mac):
    entry = existing(hass, host="thermex-esp.lan", mac=known_mac)

    with patch("custom_components.thermex_api.config_flow._resolve", return_value={"10.0.1.203"}):
        result = await discover(hass, seen())

    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "thermex-esp.lan"
    assert entry.data[CONF_MAC] == FORMATTED


async def test_a_host_name_that_cannot_be_looked_up_does_not_hide_a_hood(hass):
    existing(hass, host="nowhere.invalid")

    with patch("socket.getaddrinfo", side_effect=OSError("unknown host")):
        result = await discover(hass, seen())

    assert result["step_id"] == "discovery_confirm"


def test_resolving_a_host_name_gives_its_addresses():
    found = [(2, 1, 6, "", ("10.0.1.203", 0)), (2, 2, 17, "", ("10.0.1.203", 0))]

    with patch("socket.getaddrinfo", return_value=found):
        assert _resolve("thermex-esp.lan") == {"10.0.1.203"}
