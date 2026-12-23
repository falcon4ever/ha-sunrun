"""Signing in, and signing in again."""

from __future__ import annotations

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType

from custom_components.sunrun.config_flow import parse_contact
from custom_components.sunrun.const import DOMAIN

from .conftest import EMAIL, PHONE, SITE


async def start(hass, contact="(555) 555-0123"):
    """Open the flow and enter the phone number or email address."""
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    return await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"contact": contact}
    )


async def enter(hass, flow, code="123456"):
    """Enter a verification code."""
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"code": code}
    )
    await hass.async_block_till_done()
    return result


@pytest.mark.parametrize(
    ("text", "contact"),
    [
        ("(555) 555-0123", {"phone": PHONE}),
        ("+1 555.555.0123", {"phone": PHONE}),
        (f" {EMAIL} ", {"email": EMAIL}),
        ("555-0123", None),
        ("+44 20 7946 0000", None),
        ("someone@example", None),
        ("call 5555550123", None),
        ("", None),
    ],
)
def test_parse_contact(text, contact):
    """US phone numbers and email addresses are recognized."""
    assert parse_contact(text) == contact


@pytest.mark.usefixtures("no_secrets")
@pytest.mark.parametrize(
    ("text", "phone", "email"), [(PHONE, PHONE, None), (EMAIL, None, EMAIL)]
)
async def test_sign_in(hass, gateway, text, phone, email):
    """The requests match the portal's, and the tokens for renewal are stored."""
    result = await enter(hass, await start(hass, text))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Sunrun Solar"
    assert result["data"] == {
        **({"phone": phone} if phone else {"email": email}),
        "prospect_id": SITE,
        "pto_date": "2024-05-10",
        "access_token": gateway.valid_access,
        "refresh_token": gateway.valid_refresh,
        "token_expires_at": gateway.expires_at,
    }
    (request,) = gateway.calls("/request-passwordless")
    assert request[2] == {"email": email, "phone": phone, "prospectId": None}
    (respond,) = gateway.calls("/respond-passwordless")
    assert respond[2] == {"email": email, "phone": phone, "code": "123456"}


async def test_mistakes_can_be_corrected(hass, gateway):
    """The flow continues after invalid input."""
    flow = await start(hass, "nonsense")
    assert flow["errors"] == {"base": "invalid_contact"}
    assert not gateway.mocker.mock_calls
    flow = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"contact": PHONE}
    )
    assert (await enter(hass, flow, "12"))["errors"] == {"base": "invalid_code"}
    assert (await enter(hass, flow, "000000"))["errors"] == {"base": "invalid_auth"}
    assert (await enter(hass, flow))["type"] is FlowResultType.CREATE_ENTRY


@pytest.mark.parametrize("problem", [500, TimeoutError(), {}])
async def test_code_request_fails(hass, gateway, problem):
    """The user stays on the first step."""
    gateway.override = {"/request-passwordless": problem}
    result = await start(hass)
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize("problem", [503, {}])
async def test_outage_while_signing_in(hass, gateway, problem):
    """An outage is not reported as a wrong code."""
    flow = await start(hass)
    gateway.override = {"/respond-passwordless": problem}
    assert (await enter(hass, flow))["errors"] == {"base": "cannot_connect"}


async def test_account_without_system(hass, gateway):
    """There is nothing to set up without a solar system."""
    gateway.override = {
        "/respond-passwordless": {
            "data": {"accessToken": "synthetic-access-1"},
            "opportunitiesWithContracts": [],
        }
    }
    assert (await enter(hass, await start(hass)))["reason"] == "no_system"


@pytest.mark.usefixtures("gateway")
async def test_already_configured(hass, make_entry):
    """The same system cannot be added twice."""
    make_entry()
    result = await enter(hass, await start(hass))
    assert result["reason"] == "already_configured"


@pytest.mark.parametrize("sites", [[SITE], ["9000002", SITE]])
@pytest.mark.parametrize("contact", [{"phone": PHONE}, {"phone": None, "email": EMAIL}])
async def test_reauth(hass, gateway, make_entry, sites, contact):
    """The entry gets the new tokens and is loaded again."""
    gateway.sites = sites
    entry = make_entry(access_token="synthetic-access-0", refresh_token=None, **contact)
    flow = await entry.start_reauth_flow(hass)
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    result = await enter(hass, flow)
    assert result["reason"] == "reauth_successful"
    assert gateway.calls("/request-")[0][2]["email"] == contact.get("email")
    assert entry.data["refresh_token"] == gateway.valid_refresh
    assert entry.data["prospect_id"] == SITE
    assert entry.state is ConfigEntryState.LOADED


async def test_reauth_with_other_account(hass, gateway, make_entry):
    """The entry keeps its data if the code was for another account."""
    gateway.sites = ["9000002"]
    entry = make_entry()
    before = dict(entry.data)
    flow = await entry.start_reauth_flow(hass)
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    assert (await enter(hass, flow))["reason"] == "wrong_account"
    assert dict(entry.data) == before
