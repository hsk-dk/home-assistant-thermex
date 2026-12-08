"""Every form is fetched over HTTP, as the browser does.

Calling the flow manager is not enough: only the HTTP views turn a schema into
form fields, and that is where a schema can fail.
"""
from unittest.mock import patch

import pytest
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.thermex_api.const import DOMAIN

FLOWS = "/api/config/config_entries/flow"
OPTIONS = "/api/config/config_entries/options/flow"


@pytest.fixture
async def client(hass, hass_client, socket_enabled, enable_custom_integrations):
    assert await async_setup_component(hass, "config", {})
    return await hass_client()


@pytest.fixture
def entry(hass):
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id="thermex_forms",
        data={"host": "192.168.1.100", "api_key": "secret", "device_id": "thermex_forms"},
    )
    config_entry.add_to_hass(hass)
    return config_entry


async def form(response, step: str) -> dict:
    assert response.status == 200, await response.text()
    result = await response.json()
    assert (result["type"], result["step_id"]) == ("form", step)
    return result


def fields(result: dict) -> list[str]:
    return [field["name"] for field in result["data_schema"]]


async def test_the_add_form_and_its_error(client):
    result = await form(await client.post(FLOWS, json={"handler": DOMAIN}), "user")
    assert fields(result) == ["host", "api_key", "enable_decolight"]

    response = await client.post(
        f"{FLOWS}/{result['flow_id']}", json={"host": "http://x", "api_key": "k"}
    )
    again = await form(response, "user")
    assert again["errors"] == {"host": "invalid_host"}


async def test_the_reconfigure_form(client, entry):
    response = await client.post(FLOWS, json={"handler": DOMAIN, "entry_id": entry.entry_id})
    assert fields(await form(response, "reconfigure")) == ["host", "api_key"]


async def test_the_options_form(client, entry):
    response = await client.post(OPTIONS, json={"handler": entry.entry_id})
    assert "fan_alert_hours" in fields(await form(response, "init"))


async def test_the_reauthentication_form(hass, client, entry):
    started = await entry.start_reauth_flow(hass)
    response = await client.get(f"{FLOWS}/{started['flow_id']}")
    assert fields(await form(response, "reauth_confirm")) == ["api_key"]


async def test_the_discovery_form(hass, client):
    started = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "dhcp"},
        data=DhcpServiceInfo(ip="192.168.1.50", hostname="thermex-esp", macaddress="aabbccddeeff"),
    )
    response = await client.get(f"{FLOWS}/{started['flow_id']}")
    assert fields(await form(response, "discovery_confirm")) == ["api_key", "enable_decolight"]


async def test_the_new_address_form(hass, client, entry):
    hass.config_entries.async_update_entry(entry, data={**entry.data, "mac": "aa:bb:cc:dd:ee:ff"})
    with patch("custom_components.thermex_api.config_flow._async_still_answers", return_value=False):
        started = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": "dhcp"},
            data=DhcpServiceInfo(ip="192.168.1.77", hostname="thermex-esp", macaddress="aabbccddeeff"),
        )
    response = await client.get(f"{FLOWS}/{started['flow_id']}")
    assert fields(await form(response, "moved")) == []
