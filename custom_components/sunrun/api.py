"""Client for the private API behind portal.sunrun.com.

Exceptions and log messages here carry only an HTTP status or an error class name.
Response bodies, tokens, contact details and account IDs must not reach the log.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, tzinfo
from time import time as unix_time
from typing import Any

import aiohttp

from .const import API_BASE_URL

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=10)
# Try to renew this long before the access token expires. It lasts 24 hours.
RENEW_BEFORE_EXPIRY = 90 * 60

INTERVAL_DAY = "n-minutes"
INTERVAL_YEAR = "months"


class SunrunApiError(Exception):
    """The API could not be used. This may well be temporary."""


class SunrunAuthError(SunrunApiError):
    """Sunrun rejected the sign-in. Only a new verification code can fix this."""


@dataclass(frozen=True)
class Tokens:
    """The credentials of a signed-in session."""

    access_token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    # Unix time in seconds, or None if Sunrun did not say.
    expires_at: int | None = None


@dataclass(frozen=True)
class SignIn:
    """The outcome of a successful sign-in."""

    tokens: Tokens
    # The solar systems on the account, the default one first.
    prospect_ids: list[str] = field(repr=False)
    # When the default system was allowed to start producing, as YYYY-MM-DD.
    pto_date: str | None = field(repr=False)


@dataclass(frozen=True)
class Reading:
    """Production during one slot of a telemetry response. None means no data."""

    start: datetime
    energy_kwh: float | None
    # The average during the slot. Only reported per 15 minutes.
    power_kw: float | None


@dataclass(frozen=True)
class Telemetry:
    """A telemetry response, oldest reading first."""

    timezone: str | None
    readings: list[Reading]


def _parse_tokens(body: Any) -> Tokens | None:
    """Read the tokens from a sign-in or renewal response, if it has any."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict):
        return None
    access_token = data.get("accessToken")
    if not isinstance(access_token, str) or not access_token:
        return None
    refresh_token = data.get("refreshToken")
    expires_at = data.get("accessTokenExp")
    return Tokens(
        access_token,
        refresh_token if isinstance(refresh_token, str) and refresh_token else None,
        expires_at if type(expires_at) is int else None,
    )


def _number(value: Any) -> float | None:
    """Return a finite JSON number, or None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def _date_range(first: date, last: date, tz: tzinfo) -> dict[str, str]:
    """Return the parameters for whole days, both included."""
    start = datetime.combine(first, time.min, tz)
    end = datetime.combine(last, time(23, 59, 59, 999000), tz)
    return {
        "startDate": start.isoformat(timespec="milliseconds"),
        "endDate": end.isoformat(timespec="milliseconds"),
    }


def _parse_telemetry(body: Any) -> Telemetry:
    """Read a telemetry response."""
    data = body.get("data") if isinstance(body, dict) else None
    rows = data.get("timeSeries") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise SunrunApiError("Unexpected response format")

    readings = []
    for row in rows:
        try:
            start = datetime.fromisoformat(row["timestamp"])
        except (KeyError, TypeError, ValueError):
            continue
        if start.tzinfo is not None:
            readings.append(
                Reading(
                    start,
                    _number(row.get("ENERGY_PRODUCTION")),
                    _number(row.get("POWER_PRODUCTION")),
                )
            )
    if not readings:
        raise SunrunApiError("Response has no readings")
    timezone = body.get("siteTimezone")
    return Telemetry(
        timezone if isinstance(timezone, str) else None,
        sorted(readings, key=lambda reading: reading.start),
    )


class SunrunApi:
    """Sunrun API client."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        tokens: Tokens | None = None,
        prospect_id: str | None = None,
        on_tokens: Callable[[Tokens], None] | None = None,
    ) -> None:
        """Initialize the client.

        `on_tokens` is called with renewed tokens, so that the owner can store them.
        """
        self._session = session
        self._tokens = tokens
        self._prospect_id = prospect_id
        self._on_tokens = on_tokens
        self._tried_early_renewal = False
        self._code_token: str | None = None
        # One request at a time, so that tokens are not renewed twice
        self._lock = asyncio.Lock()

    async def request_code(
        self, *, phone: str | None = None, email: str | None = None
    ) -> None:
        """Have Sunrun send a verification code by text message or email."""
        body = await self._request(
            "POST",
            "/portal-auth/request-passwordless",
            payload={"email": email, "phone": phone, "prospectId": None},
        )
        token = body.get("token") if isinstance(body, dict) else None
        if not isinstance(token, str) or not token:
            raise SunrunApiError("Unexpected response format")
        self._code_token = token

    async def sign_in(
        self, code: str, *, phone: str | None = None, email: str | None = None
    ) -> SignIn:
        """Exchange the verification code for tokens."""
        if self._code_token is None:
            raise SunrunAuthError("No code was requested")
        body = await self._request(
            "POST",
            "/portal-auth/respond-passwordless",
            access_token=self._code_token,
            payload={"email": email, "phone": phone, "code": code},
            rejected_is_auth_error=True,
        )
        tokens = _parse_tokens(body)
        if tokens is None:
            raise SunrunApiError("Unexpected response format")
        systems = [
            item
            for item in body.get("opportunitiesWithContracts") or []
            if isinstance(item, dict) and item.get("prospect_id")
        ]
        contract = systems[0].get("contract") if systems else None
        pto_date = contract.get("ptoDate") if isinstance(contract, dict) else None
        return SignIn(
            tokens,
            [str(item["prospect_id"]) for item in systems],
            pto_date if isinstance(pto_date, str) else None,
        )

    async def get_telemetry(
        self, interval: str, first: date, last: date, tz: tzinfo
    ) -> Telemetry:
        """Get production from the first through the last day, both included."""
        body = await self._get(
            "/pxe-portal/unified-telemetry",
            {
                "prospectId": self._prospect_id or "",
                "interval": interval,
                **_date_range(first, last, tz),
            },
        )
        return _parse_telemetry(body)

    async def get_daily_energy(
        self, first: date, last: date, tz: tzinfo
    ) -> dict[date, float]:
        """Get the final energy in kWh of finished days, for any number of days."""
        rows = await self._get_final("daily", first, last, tz)
        return {start.date(): energy for start, energy in rows.items()}

    async def get_slot_energy(
        self, first: date, last: date, tz: tzinfo
    ) -> dict[datetime, float]:
        """Get the final energy in kWh by start of the 15 minutes, for up to a week.

        Unlike in telemetry, the timestamps always mark the start. Slots at night can
        be missing.
        """
        rows = await self._get_final("minute", first, last, tz)
        return {start: energy for start, energy in rows.items() if start.tzinfo}

    async def _get_final(
        self, kind: str, first: date, last: date, tz: tzinfo
    ) -> dict[datetime, float]:
        """Get final values from the API of the previous portal."""
        rows = await self._get(
            f"/performance-api/v1/site-production-{kind}/{self._prospect_id}",
            _date_range(first, last, tz),
        )
        if not isinstance(rows, list):
            raise SunrunApiError("Unexpected response format")
        result = {}
        for row in rows:
            try:
                start = datetime.fromisoformat(row["timestamp"])
                # "solar" is an estimate that is slightly higher
                energy = _number(row["pvSolar"])
            except (KeyError, TypeError, ValueError):
                continue
            if energy is not None and first <= start.date() <= last:
                result[start] = energy
        return result

    async def _get(self, path: str, params: dict[str, str]) -> Any:
        """Get data, renewing the access token if needed."""
        async with self._lock:
            return await self._get_locked(path, params)

    async def _get_locked(self, path: str, params: dict[str, str]) -> Any:
        if self._tokens is None or not self._prospect_id:
            raise SunrunAuthError("Not signed in")

        await self._renew_early()
        try:
            return await self._request(
                "GET", path, access_token=self._tokens.access_token, params=params
            )
        except SunrunAuthError as err:
            rejection = err

        if not await self._renew():
            expires_at = self._tokens.expires_at
            if self._tokens.refresh_token and expires_at and unix_time() < expires_at:
                # Sunrun still accepts the session, so a new code would not help.
                raise SunrunApiError(f"Request refused ({rejection})")
            raise rejection
        return await self._request(
            "GET", path, access_token=self._tokens.access_token, params=params
        )

    async def _renew_early(self) -> None:
        """Try once to renew an access token that is about to expire.

        This is only a precaution, so a failure is ignored. If the token really has
        expired, the next request is rejected and handled in _get.
        """
        expires_at = self._tokens.expires_at if self._tokens else None
        if (
            expires_at is None
            or self._tried_early_renewal
            or unix_time() < expires_at - RENEW_BEFORE_EXPIRY
        ):
            return
        self._tried_early_renewal = True
        try:
            await self._renew()
        except SunrunApiError as err:
            _LOGGER.debug("Could not renew the sign-in early: %s", err)

    async def _renew(self) -> bool:
        """Ask Sunrun for new tokens with the refresh token, as its portal does.

        Returns False if there is no refresh token or Sunrun issued no new tokens.
        """
        if self._tokens is None or not self._tokens.refresh_token:
            return False
        tokens = _parse_tokens(
            await self._request(
                "GET",
                "/pxe-portal/user",
                access_token=self._tokens.access_token,
                refresh_token=self._tokens.refresh_token,
            )
        )
        if tokens is None or tokens.access_token == self._tokens.access_token:
            _LOGGER.debug("Sunrun did not issue new tokens")
            return False
        self._tokens = Tokens(
            tokens.access_token,
            tokens.refresh_token or self._tokens.refresh_token,
            tokens.expires_at,
        )
        self._tried_early_renewal = False
        _LOGGER.debug("Renewed the sign-in")
        if self._on_tokens:
            self._on_tokens(self._tokens)
        return True

    async def _request(
        self,
        method: str,
        path: str,
        *,
        access_token: str | None = None,
        refresh_token: str | None = None,
        params: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        rejected_is_auth_error: bool = False,
    ) -> Any:
        """Send one request and return the decoded JSON body."""
        headers = {"Accept": "application/json", "User-Agent": "HomeAssistant/Sunrun"}
        if access_token:
            headers["Authorization"] = access_token
        if refresh_token:
            headers["RefreshToken"] = refresh_token

        # `from None` because the text of aiohttp's exceptions can include the URL,
        # which contains the account's ID.
        try:
            async with self._session.request(
                method,
                f"{API_BASE_URL}{path}",
                params=params,
                json=payload,
                headers=headers,
                timeout=REQUEST_TIMEOUT,
                # A redirect could carry credentials to another host.
                allow_redirects=False,
            ) as response:
                status = response.status
                if status == 200:
                    return await response.json(content_type=None)
                is_json = "json" in response.headers.get("Content-Type", "").lower()
        except TimeoutError:
            raise SunrunApiError("Request timed out") from None
        except aiohttp.ClientError as err:
            raise SunrunApiError(f"Network error: {type(err).__name__}") from None
        except ValueError:
            raise SunrunApiError("Response is not valid JSON") from None

        # The CDN in front of the API has 403 pages of its own, in HTML. Those mean
        # that the request was blocked, not that the sign-in is invalid.
        if (
            status == 401
            or (status == 403 and is_json)
            or (rejected_is_auth_error and status in (400, 404, 409, 422))
        ):
            raise SunrunAuthError(f"HTTP {status}")
        raise SunrunApiError(f"HTTP {status}")
