"""Config, reauth, reconfigure and options flows, run through Home Assistant's flow manager.

Every flow is driven the way the UI does it (``hass.config_entries.flow`` / ``.options``) and
checked on its terminal result, so the steps, the schemas and the translations are tested together.
"""
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_DEVICE_ID, CONF_HOST
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.thermex_api import config_flow
from custom_components.thermex_api.config_flow import (
    OPTIONS_SCHEMA,
    STEP_DISCOVERY_DATA_SCHEMA,
    STEP_RECONFIGURE_DATA_SCHEMA,
    STEP_USER_DATA_SCHEMA,
    ConfigFlow,
    OptionsFlowHandler,
)
from custom_components.thermex_api.const import DOMAIN
from custom_components.thermex_api.hub import ThermexAuthError

VALIDATE = "custom_components.thermex_api.config_flow._async_validate_connection"
HUB = "custom_components.thermex_api.config_flow.ThermexHub"
TRANSLATIONS = Path(__file__).parent.parent / "custom_components" / DOMAIN / "translations"


@pytest.fixture(autouse=True)
def _setup(enable_custom_integrations):
    """Never really set an entry up: the flows are what is under test."""
    with patch("custom_components.thermex_api.async_setup_entry", return_value=True), patch(
        "custom_components.thermex_api.async_unload_entry", return_value=True
    ):
        yield


@pytest.fixture
def connects():
    with patch(VALIDATE, return_value=None) as validate:
        yield validate


def make_entry(hass, host="192.168.1.100", title=None, **extra) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title=title or host,
        unique_id="thermex_abc",
        data={CONF_HOST: host, "api_key": "old", CONF_DEVICE_ID: "thermex_abc"},
        options={"enable_decolight": False},
        **extra,
    )
    entry.add_to_hass(hass)
    return entry


async def start_user(hass):
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})


USER_INPUT = {CONF_HOST: "192.168.1.100", "api_key": "secret", "enable_decolight": False}


# --- user flow ------------------------------------------------------------------------------


async def test_user_flow_shows_the_form(hass):
    result = await start_user(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_user_flow_creates_the_entry(hass, connects):
    result = await start_user(hass)

    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "192.168.1.100"
    assert result["data"][CONF_HOST] == "192.168.1.100"
    assert result["data"]["api_key"] == "secret"
    assert result["options"] == {"enable_decolight": False}
    connects.assert_awaited_once_with(hass, "192.168.1.100", "secret")


async def test_new_entry_gets_a_generated_id_not_the_ip(hass, connects):
    result = await start_user(hass)

    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)

    device_id = result["data"][CONF_DEVICE_ID]
    assert re.fullmatch(r"thermex_[0-9a-f]{12}", device_id)
    assert result["result"].unique_id == device_id


@pytest.mark.parametrize("decolight", [True, False])
async def test_the_decolight_is_chosen_when_the_hood_is_added(hass, connects, decolight):
    result = await start_user(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, "enable_decolight": decolight}
    )

    assert result["options"] == {"enable_decolight": decolight}
    assert "enable_decolight" not in result["data"]


async def test_the_decolight_is_off_unless_asked_for(hass, connects):
    result = await start_user(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.168.1.100", "api_key": "secret"}
    )

    assert result["options"] == {"enable_decolight": False}


async def test_the_same_address_cannot_be_added_twice(hass, connects):
    make_entry(hass)
    result = await start_user(hass)

    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    connects.assert_not_called()
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


@pytest.mark.parametrize("error", ["invalid_auth", "cannot_connect"])
async def test_user_flow_error_can_be_corrected(hass, error):
    result = await start_user(hass)

    with patch(VALIDATE, return_value=error):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": error}

    with patch(VALIDATE, return_value=None):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    assert result["type"] is FlowResultType.CREATE_ENTRY


# --- the connection test ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("connect", "expected"),
    [
        (None, None),
        (ThermexAuthError("rejected"), "invalid_auth"),
        (OSError("unreachable"), "cannot_connect"),
        (TimeoutError(), "cannot_connect"),
    ],
)
async def test_validate_connection_maps_errors_and_always_closes_the_hub(hass, connect, expected):
    with patch(f"{HUB}.connect", AsyncMock(side_effect=connect)), patch(
        f"{HUB}.close", AsyncMock()
    ) as close:
        assert await config_flow._async_validate_connection(hass, "h", "k") == expected

    close.assert_awaited_once()


async def test_a_failing_close_does_not_hide_the_result(hass):
    with patch(f"{HUB}.connect", AsyncMock()), patch(
        f"{HUB}.close", AsyncMock(side_effect=RuntimeError("boom"))
    ):
        assert await config_flow._async_validate_connection(hass, "h", "k") is None

    with patch(f"{HUB}.connect", AsyncMock(side_effect=ThermexAuthError("x"))), patch(
        f"{HUB}.close", AsyncMock(side_effect=RuntimeError("boom"))
    ):
        assert await config_flow._async_validate_connection(hass, "h", "k") == "invalid_auth"


# --- reauth ----------------------------------------------------------------------------------


async def test_reauth_asks_for_the_password_and_updates_it(hass, connects):
    entry = make_entry(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["description_placeholders"]["host"] == "192.168.1.100"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "new"})

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["api_key"] == "new"
    assert entry.data[CONF_HOST] == "192.168.1.100"
    connects.assert_awaited_once_with(hass, "192.168.1.100", "new")


@pytest.mark.parametrize("error", ["invalid_auth", "cannot_connect"])
async def test_reauth_error_can_be_corrected(hass, error):
    entry = make_entry(hass)
    result = await entry.start_reauth_flow(hass)

    with patch(VALIDATE, return_value=error):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "bad"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": error}
    assert entry.data["api_key"] == "old"

    with patch(VALIDATE, return_value=None):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "good"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data["api_key"] == "good"


# --- reconfigure -----------------------------------------------------------------------------


async def test_reconfigure_form_is_prefilled(hass):
    entry = make_entry(hass)

    result = await entry.start_reconfigure_flow(hass)

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    (host,) = [k for k in result["data_schema"].schema if str(k) == "host"]
    assert host.description == {"suggested_value": "192.168.1.100"}


async def test_reconfigure_does_not_send_the_stored_password_back(hass):
    entry = make_entry(hass)

    result = await entry.start_reconfigure_flow(hass)

    (key,) = [k for k in result["data_schema"].schema if str(k) == "api_key"]
    assert key.description is None or "suggested_value" not in key.description
    assert "'old'" not in str(result)


async def test_the_password_is_asked_for_as_a_password():
    from homeassistant.helpers.selector import TextSelector

    from custom_components.thermex_api.config_flow import (
        STEP_DISCOVERY_DATA_SCHEMA,
        STEP_RECONFIGURE_DATA_SCHEMA,
        STEP_USER_DATA_SCHEMA,
    )

    for schema in (STEP_USER_DATA_SCHEMA, STEP_RECONFIGURE_DATA_SCHEMA, STEP_DISCOVERY_DATA_SCHEMA):
        (key,) = [k for k in schema.schema if str(k) == "api_key"]
        assert isinstance(schema.schema[key], TextSelector)
        assert schema.schema[key].config["type"] == "password"


async def test_reconfigure_to_another_address_forgets_the_learned_mac(hass, connects):
    entry = make_entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "mac": "44:17:93:aa:bb:cc"}
    )
    result = await entry.start_reconfigure_flow(hass)

    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.168.1.200", "api_key": "new"}
    )

    assert "mac" not in entry.data
    assert entry.data["host"] == "192.168.1.200"


async def test_reconfigure_forgets_the_mac_even_for_the_same_address(hass, connects):
    """It may have been learned from another device announcing the hood's address."""
    entry = make_entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "mac": "44:17:93:aa:bb:cc"}
    )
    result = await entry.start_reconfigure_flow(hass)

    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.168.1.100", "api_key": "new"}
    )

    assert "mac" not in entry.data


async def test_the_host_is_trimmed(hass, connects):
    result = await start_user(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, CONF_HOST: "  192.168.1.100 "}
    )

    assert result["data"][CONF_HOST] == "192.168.1.100"
    connects.assert_awaited_once_with(hass, "192.168.1.100", "secret")


@pytest.mark.parametrize(
    "host", ["", "evil.com:80/x?", "user@host", "192.168.1.1/24", "http://x", "host name", "a" * 300]
)
async def test_a_host_that_could_change_the_address_is_refused(hass, connects, host):
    result = await start_user(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, CONF_HOST: host}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"host": "invalid_host"}
    connects.assert_not_called()


async def test_reconfigure_refuses_a_bad_host_and_changes_nothing(hass, connects):
    entry = make_entry(hass)
    before = dict(entry.data)
    result = await entry.start_reconfigure_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "http://x", "api_key": "new"}
    )

    assert result["errors"] == {"host": "invalid_host"}
    assert dict(entry.data) == before
    connects.assert_not_called()


@pytest.mark.parametrize("host", ["192.168.1.100", "thermex", "hood.local", "my-hood.lan"])
async def test_addresses_and_host_names_are_accepted(hass, connects, host):
    result = await start_user(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {**USER_INPUT, CONF_HOST: host}
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_reconfigure_updates_host_and_password_and_the_title_follows(hass, connects):
    entry = make_entry(hass)
    result = await entry.start_reconfigure_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.168.1.200", "api_key": "new"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["host"] == "192.168.1.200"
    assert entry.data["api_key"] == "new"
    assert entry.data[CONF_DEVICE_ID] == "thermex_abc"  # the identity never changes
    assert entry.title == "192.168.1.200"
    connects.assert_awaited_once_with(hass, "192.168.1.200", "new")


@pytest.mark.parametrize("typed", [{}, {"api_key": ""}])
async def test_reconfigure_without_a_password_keeps_the_current_one(hass, connects, typed):
    entry = make_entry(hass)
    result = await entry.start_reconfigure_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.168.1.200", **typed}
    )

    assert result["reason"] == "reconfigure_successful"
    assert entry.data["host"] == "192.168.1.200"
    assert entry.data["api_key"] == "old"
    connects.assert_awaited_once_with(hass, "192.168.1.200", "old")


async def test_reconfigure_keeps_a_title_the_user_chose(hass, connects):
    entry = make_entry(hass, title="Kitchen hood")
    result = await entry.start_reconfigure_flow(hass)

    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.168.1.200", "api_key": "k"}
    )

    assert entry.title == "Kitchen hood"
    assert entry.data["host"] == "192.168.1.200"


async def test_reconfigure_allows_the_same_host_for_a_password_change(hass, connects):
    entry = make_entry(hass)
    result = await entry.start_reconfigure_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.168.1.100", "api_key": "new"}
    )

    assert result["reason"] == "reconfigure_successful"
    assert entry.data["api_key"] == "new"


async def test_reconfigure_rejects_a_host_used_by_another_hood(hass, connects):
    entry = make_entry(hass)
    other = MockConfigEntry(
        domain=DOMAIN, unique_id="thermex_other", data={CONF_HOST: "192.168.1.201", "api_key": "k"}
    )
    other.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.168.1.201", "api_key": "k"}
    )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "host_in_use"}
    assert entry.data["host"] == "192.168.1.100"
    connects.assert_not_called()


@pytest.mark.parametrize("error", ["invalid_auth", "cannot_connect"])
async def test_reconfigure_error_can_be_corrected(hass, error):
    entry = make_entry(hass)
    result = await entry.start_reconfigure_flow(hass)

    with patch(VALIDATE, return_value=error):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "192.168.1.250", "api_key": "k"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}
    assert entry.data["host"] == "192.168.1.100"

    with patch(VALIDATE, return_value=None):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "192.168.1.250", "api_key": "k"}
        )
    assert result["reason"] == "reconfigure_successful"
    assert entry.data["host"] == "192.168.1.250"


# --- options ---------------------------------------------------------------------------------


async def test_options_flow_shows_the_current_values_and_saves_changes(hass):
    entry = make_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "enable_decolight": True,
            "fan_alert_hours": 120,
            "fan_alert_days": 100,
            "fan_auto_off_delay": 30,
        },
    )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        "enable_decolight": True,
        "fan_alert_hours": 120,
        "fan_alert_days": 100,
        "fan_auto_off_delay": 30,
    }


def test_the_options_are_number_boxes_with_units():
    from homeassistant.helpers.selector import NumberSelector

    units = {}
    for key, validator in OPTIONS_SCHEMA.schema.items():
        if str(key) == "enable_decolight":
            continue
        selector = validator.validators[0]
        assert isinstance(selector, NumberSelector)
        units[str(key)] = (selector.config["unit_of_measurement"], selector.config["min"], selector.config["max"])

    assert units == {
        "fan_alert_hours": ("h", 1, 1000),
        "fan_alert_days": ("d", 1, 365),
        "fan_auto_off_delay": ("min", 1, 120),
    }


def test_the_options_are_stored_as_whole_numbers():
    saved = OPTIONS_SCHEMA({"fan_alert_hours": 12.0, "fan_alert_days": 30.0, "fan_auto_off_delay": 15.0})

    assert saved == {"enable_decolight": False, "fan_alert_hours": 12, "fan_alert_days": 30, "fan_auto_off_delay": 15}
    assert all(type(saved[k]) is int for k in ("fan_alert_hours", "fan_alert_days", "fan_auto_off_delay"))


def test_the_options_keep_their_defaults():
    saved = OPTIONS_SCHEMA({})

    assert (saved["fan_alert_hours"], saved["fan_alert_days"], saved["fan_auto_off_delay"]) == (30, 90, 10)


async def test_options_flow_rejects_values_out_of_range(hass):
    entry = make_entry(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)

    with pytest.raises(InvalidData):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {"fan_alert_hours": 0}
        )


def test_options_flow_reloads_the_entry_automatically():
    from homeassistant.config_entries import OptionsFlowWithReload

    assert issubclass(OptionsFlowHandler, OptionsFlowWithReload)
    assert isinstance(ConfigFlow.async_get_options_flow(None), OptionsFlowHandler)


# --- schemas and translations ----------------------------------------------------------------


def test_the_decolight_schema_defaults_to_off():
    assert STEP_USER_DATA_SCHEMA({CONF_HOST: "h", "api_key": "k"})["enable_decolight"] is False


def test_reconfigure_does_not_ask_for_the_decolight():
    assert "enable_decolight" not in {str(k) for k in STEP_RECONFIGURE_DATA_SCHEMA.schema}


def schema_fields():
    """(step path, field names) of every form of the config and options flows."""
    return {
        ("config", "user"): STEP_USER_DATA_SCHEMA,
        ("config", "discovery_confirm"): STEP_DISCOVERY_DATA_SCHEMA,
        ("config", "reconfigure"): STEP_RECONFIGURE_DATA_SCHEMA,
        ("options", "init"): OPTIONS_SCHEMA,
    }


@pytest.mark.parametrize("language", sorted(p.stem for p in TRANSLATIONS.glob("*.json")))
def test_every_field_is_labelled_and_explained(language):
    translations = json.loads((TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8"))

    for (section, step), schema in schema_fields().items():
        fields = {str(key) for key in schema.schema}
        texts = translations[section]["step"][step]
        assert set(texts["data"]) == fields, (section, step)
        assert set(texts["data_description"]) == fields, (section, step)
    reauth = translations["config"]["step"]["reauth_confirm"]
    assert set(reauth["data"]) == set(reauth["data_description"]) == {"api_key"}
