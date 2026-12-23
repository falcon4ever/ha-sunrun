"""A synthetic Sunrun gateway.

The fixtures have the structure of real responses: field names, nulls, time slots.
All values are invented.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.sunrun.const import DOMAIN

BASE = "https://gateway.sunrun.com"
PHONE = "+15555550123"
EMAIL = "someone@example.com"
SITE = "9000001"
TZ = ZoneInfo("America/Denver")
# Shortly after the last reading in the fixture, which covers 12:30 to 12:45
NOW = datetime(2026, 12, 23, 12, 46, 48, tzinfo=TZ)
DAY = 24 * 3600
SECRETS = (PHONE, EMAIL, SITE, "synthetic-", "body-text")


def fixture(name: str) -> dict[str, Any]:
    """Load a sanitized response."""
    path = Path(__file__).parent / "fixtures" / f"{name}.json"
    return json.loads(path.read_text())


class Gateway:
    """Answers like Sunrun and keeps track of which tokens are valid."""

    def __init__(self, mocker: AiohttpClientMocker) -> None:
        """Register the endpoints."""
        self.mocker = mocker
        self.valid_access = "synthetic-access-1"
        self.valid_refresh = "synthetic-refresh-1"
        self.renews = True
        self.rejection = (401, "application/json")
        self.sites = [SITE]
        self.expires_at = int(NOW.timestamp()) + DAY
        # Part of a URL -> status, exception or body, to change a response
        self.override: dict[str, Any] = {}
        # Today's readings, and the energy of each month
        self.day = fixture("telemetry_day")
        self.months: dict[tuple[int, int], float | None] = {
            **{(2024, month): 10.0 for month in range(5, 13)},
            **{(2025, month): 20.0 for month in range(1, 13)},
            **{(2026, month): 100.0 * month for month in range(1, 13)},
        }
        # Final energy in kWh of finished days, by start of the slot
        self.final: dict[date, dict[datetime, float]] = {}
        self.without_details: set[date] = set()
        for method, path in (
            ("post", "/portal-auth/request-passwordless"),
            ("post", "/portal-auth/respond-passwordless"),
            ("get", "/pxe-portal/user"),
            ("get", "/pxe-portal/unified-telemetry"),
            ("get", f"/performance-api/v1/site-production-daily/{SITE}"),
            ("get", f"/performance-api/v1/site-production-minute/{SITE}"),
        ):
            getattr(mocker, method)(f"{BASE}{path}", side_effect=self._answer)

    def calls(self, fragment: str) -> list[tuple]:
        """Return the requests with this text in their URL."""
        return [call for call in self.mocker.mock_calls if fragment in str(call[1])]

    def _tokens(self) -> dict[str, Any]:
        return {
            **fixture("sign_in")["data"],
            "accessToken": self.valid_access,
            "refreshToken": self.valid_refresh,
            "accessTokenExp": self.expires_at,
        }

    def _year(self, year: int) -> dict[str, Any]:
        body = fixture("telemetry_year")
        for month, row in enumerate(body["data"]["timeSeries"], 1):
            start = datetime(year, month, 1, tzinfo=TZ)
            row["timestamp"] = start.isoformat(timespec="milliseconds")
            row["ENERGY_PRODUCTION"] = self.months.get((year, month))
        return body

    def _final(self, path: str, query) -> list[dict[str, Any]]:
        """Return finished days like the previous portal does, newest first."""
        first = date.fromisoformat(query["startDate"][:10])
        last = date.fromisoformat(query["endDate"][:10])
        rows = []
        for day, slots in self.final.items():
            if not first <= day <= last:
                continue
            values = {day.isoformat(): sum(slots.values())}
            if "minute" in path:
                if day in self.without_details:
                    continue
                values = {
                    slot.isoformat(timespec="milliseconds"): energy
                    for slot, energy in slots.items()
                }
            rows += [
                {"timestamp": key, "pvSolar": value, "solar": value * 1.02564}
                for key, value in values.items()
            ]
        return sorted(rows, key=lambda row: row["timestamp"], reverse=True)

    async def _answer(self, method, url, data):
        def reply(status, body=None, content_type="application/json"):
            return AiohttpClientMockResponse(
                method,
                url,
                status=status,
                json={"message": "body-text"} if body is None else body,
                headers={"Content-Type": content_type},
            )

        headers = self.mocker.mock_calls[-1][3]
        for fragment, answer in self.override.items():
            if fragment in str(url):
                if isinstance(answer, Exception):
                    raise answer
                return reply(answer) if isinstance(answer, int) else reply(200, answer)

        if url.path.endswith("request-passwordless"):
            return reply(200, fixture("request_code"))
        if url.path.endswith("respond-passwordless"):
            if (
                headers.get("Authorization") != "synthetic-code-token"
                or data["code"] != "123456"
            ):
                return reply(400)
            body = fixture("sign_in")
            (system,) = body["opportunitiesWithContracts"]
            body["opportunitiesWithContracts"] = [
                {**deepcopy(system), "prospect_id": site} for site in self.sites
            ]
            return reply(200, {**body, "data": self._tokens()})
        if url.path.endswith("/user"):
            if headers.get("RefreshToken") != self.valid_refresh:
                return reply(401)
            if not self.renews:
                return reply(200, fixture("user"))
            self.valid_access += "x"
            self.valid_refresh += "x"
            self.expires_at += DAY
            return reply(200, {**fixture("user"), "data": self._tokens()})

        if headers.get("Authorization") != self.valid_access:
            return reply(self.rejection[0], content_type=self.rejection[1])
        if "site-production" in url.path:
            return reply(200, self._final(url.path, url.query))
        assert url.query["prospectId"] == SITE
        if url.query["interval"] == "n-minutes":
            return reply(200, self.day)
        return reply(200, self._year(int(url.query["startDate"][:4])))


@pytest.fixture(autouse=True)
def _environment(recorder_mock, enable_custom_integrations, freezer, monkeypatch):
    """Let Home Assistant load the integration, at the time of the fixtures."""
    monkeypatch.setattr("custom_components.sunrun.history.REQUEST_PAUSE", 0)
    freezer.move_to(NOW)


@pytest.fixture
def gateway(aioclient_mock: AiohttpClientMocker) -> Gateway:
    """Return the synthetic gateway."""
    return Gateway(aioclient_mock)


@pytest.fixture
def make_entry(hass):
    """Return a function that adds a config entry."""

    def make(expires_in: int | None = DAY, **data) -> MockConfigEntry:
        expires_at = None if expires_in is None else int(NOW.timestamp()) + expires_in
        entry = MockConfigEntry(
            domain=DOMAIN,
            title="Sunrun Solar",
            unique_id=SITE,
            data={
                "phone": PHONE,
                "prospect_id": SITE,
                "pto_date": "2024-05-10",
                "access_token": "synthetic-access-1",
                "refresh_token": "synthetic-refresh-1",
                "token_expires_at": expires_at,
                **data,
            },
        )
        entry.add_to_hass(hass)
        return entry

    return make


@pytest.fixture
def poll(hass, freezer):
    """Return a function that polls once more, optionally at a later time."""

    async def run(entry: MockConfigEntry, later: timedelta = timedelta()) -> None:
        freezer.tick(later)
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()

    return run


@pytest.fixture
def no_secrets(caplog):
    """Check after a test that nothing private was logged, even at debug level."""
    caplog.set_level("DEBUG")
    yield
    lines = [
        f"{record.getMessage()} {record.exc_text or ''}"
        for when in ("setup", "call")
        for record in caplog.get_records(when)
        if record.name.startswith(("custom_components.sunrun", "homeassistant.config"))
    ]
    assert lines
    for secret in SECRETS:
        assert not [line for line in lines if secret in line]


async def setup(hass, entry) -> None:
    """Set up the integration."""
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
