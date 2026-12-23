"""Token renewal and handling of rejected requests."""

from __future__ import annotations

import aiohttp
import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.sunrun.const import DOMAIN

from .conftest import PHONE, SITE, setup

POWER = "sensor.sunrun_solar_system_current_power"


def reauth_flows(hass):
    """Return the open prompts to sign in again."""
    return [
        flow
        for flow in hass.config_entries.flow.async_progress()
        if flow["handler"] == DOMAIN and flow["context"]["source"] == "reauth"
    ]


async def test_valid_token_is_not_renewed(hass, gateway, make_entry):
    """A fresh token is used as it is, and the refresh token is not sent around."""
    entry = make_entry()
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert not gateway.calls("/user")
    for call in gateway.mocker.mock_calls:
        assert call[3]["Authorization"] == "synthetic-access-1"
        assert "RefreshToken" not in call[3]


@pytest.mark.usefixtures("no_secrets")
@pytest.mark.parametrize("status", [401, 403])
async def test_expired_token_is_renewed(hass, gateway, make_entry, status):
    """A rejected request leads to one renewal, and the new tokens are stored."""
    gateway.rejection = (status, "application/json")
    gateway.valid_access = "synthetic-access-2"
    entry = make_entry(expires_in=None)
    await setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert not reauth_flows(hass)
    (renewal,) = gateway.calls("/user")
    assert renewal[3]["Authorization"] == "synthetic-access-1"
    assert renewal[3]["RefreshToken"] == "synthetic-refresh-1"
    assert entry.data["access_token"] == gateway.valid_access
    assert entry.data["refresh_token"] == gateway.valid_refresh
    assert entry.data["token_expires_at"] == gateway.expires_at
    assert entry.data["phone"] == PHONE


async def test_renewed_before_expiry(hass, gateway, make_entry):
    """A token that is about to expire is renewed before it is rejected."""
    entry = make_entry(expires_in=1800)
    await setup(hass, entry)
    assert len(gateway.calls("/user")) == 1
    assert entry.data["access_token"] == gateway.valid_access != "synthetic-access-1"


async def test_early_renewal_is_tried_once(hass, gateway, make_entry, poll):
    """If Sunrun does not renew yet, the still valid token is used."""
    gateway.renews = False
    entry = make_entry(expires_in=1800)
    await setup(hass, entry)
    await poll(entry)
    assert entry.state is ConfigEntryState.LOADED
    assert len(gateway.calls("/user")) == 1
    assert not reauth_flows(hass)


@pytest.mark.usefixtures("no_secrets")
@pytest.mark.parametrize("case", ["no_refresh_token", "refused", "nothing_issued"])
async def test_reauth_when_not_renewable(hass, gateway, make_entry, case):
    """The user is asked to sign in only if Sunrun does not renew the tokens."""
    data = {"refresh_token": None} if case == "no_refresh_token" else {}
    if case == "refused":
        gateway.valid_refresh = "synthetic-refresh-other"
    if case == "nothing_issued":
        gateway.renews = False
    gateway.valid_access = "synthetic-access-2"
    entry = make_entry(expires_in=-60, **data)
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(reauth_flows(hass)) == 1


async def test_rejection_while_loading_past_years(hass, gateway, make_entry):
    """Past years are optional, but a rejected sign-in still counts."""
    gateway.renews = False
    gateway.override = {"startDate=2025": 401}
    entry = make_entry(expires_in=None)
    await setup(hass, entry)
    assert len(reauth_flows(hass)) == 1


@pytest.mark.usefixtures("no_secrets")
@pytest.mark.parametrize(
    "problem",
    [
        500,
        302,
        429,
        TimeoutError(),
        aiohttp.ClientError(f"https://gateway.sunrun.com/?prospectId={SITE}"),
        [],
        {"data": None},
        {"data": {"timeSeries": []}},
        {"data": {"timeSeries": [None, {"timestamp": "x"}]}},
    ],
)
async def test_outage_recovers_without_reauth(hass, gateway, make_entry, poll, problem):
    """An outage or odd response makes entities unavailable until it is over."""
    entry = make_entry()
    await setup(hass, entry)
    gateway.override = {"telemetry": problem}
    await poll(entry)
    assert hass.states.get(POWER).state == "unavailable"
    assert not reauth_flows(hass)

    gateway.override = {}
    await poll(entry)
    assert hass.states.get(POWER).state != "unavailable"


@pytest.mark.parametrize("problem", [503, TimeoutError()])
async def test_outage_during_renewal(hass, gateway, make_entry, poll, problem):
    """A renewal that could not be attempted is not a rejected sign-in."""
    entry = make_entry()
    await setup(hass, entry)
    gateway.valid_access = "synthetic-access-2"
    gateway.override = {"/user": problem}
    await poll(entry)
    assert not reauth_flows(hass)

    gateway.override = {}
    await poll(entry)
    assert entry.data["access_token"] == gateway.valid_access


async def test_cdn_block_is_not_a_rejection(hass, gateway, make_entry, poll):
    """An HTML 403 comes from the CDN and says nothing about the tokens."""
    entry = make_entry()
    await setup(hass, entry)
    gateway.rejection = (403, "text/html")
    gateway.valid_access = "synthetic-access-2"
    await poll(entry)
    assert not gateway.calls("/user")
    assert not reauth_flows(hass)


async def test_refusal_while_session_is_valid(hass, gateway, make_entry, poll):
    """A new code does not help if the unexpired session is still accepted."""
    entry = make_entry()
    await setup(hass, entry)
    gateway.renews = False
    gateway.valid_access = "synthetic-access-2"
    await poll(entry)
    assert hass.states.get(POWER).state == "unavailable"
    assert not reauth_flows(hass)


async def test_requests_are_limited(hass, gateway, make_entry, monkeypatch):
    """Requests have a timeout and do not follow redirects."""
    seen = []
    original = gateway.mocker.match_request

    async def spy(method, url, **kwargs):
        seen.append((kwargs.get("allow_redirects"), kwargs.get("timeout")))
        return await original(method, url, **kwargs)

    monkeypatch.setattr(gateway.mocker, "match_request", spy)
    await setup(hass, make_entry())
    assert seen
    assert all(redirects is False and limit.total == 30 for redirects, limit in seen)
