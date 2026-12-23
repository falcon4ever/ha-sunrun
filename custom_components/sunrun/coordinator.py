"""Data update coordinator for the Sunrun integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    INTERVAL_DAY,
    INTERVAL_YEAR,
    SunrunApi,
    SunrunApiError,
    SunrunAuthError,
    Telemetry,
    Tokens,
)
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_PROSPECT_ID,
    CONF_PTO_DATE,
    CONF_REFRESH_TOKEN,
    CONF_TOKEN_EXPIRES_AT,
    DOMAIN,
    MAX_POWER_AGE,
    SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

type SunrunConfigEntry = ConfigEntry[SunrunCoordinator]


@dataclass(frozen=True)
class Production:
    """What the sensors show. Energy is in kWh, None means unknown."""

    power_w: int | None
    last_reading: datetime | None
    today: float | None
    this_month: float | None
    this_year: float | None
    lifetime: float | None
    # Midnight at the solar system, when the energy of today started from zero.
    day_start: datetime
    # Energy of today by the UTC hour in which it was produced
    today_by_hour: dict[datetime, float]


def token_data(tokens: Tokens) -> dict[str, Any]:
    """Return the config entry data that holds the tokens."""
    return {
        CONF_ACCESS_TOKEN: tokens.access_token,
        CONF_REFRESH_TOKEN: tokens.refresh_token,
        CONF_TOKEN_EXPIRES_AT: tokens.expires_at,
    }


def hour_of(moment: datetime) -> datetime:
    """Return the start of the hour in UTC."""
    return dt_util.as_utc(moment).replace(minute=0, second=0, microsecond=0)


def _first_day(pto_date: str | None) -> date | None:
    """Return the day on which the system started producing."""
    try:
        return date.fromisoformat(pto_date or "")
    except ValueError:
        return None


class SunrunCoordinator(DataUpdateCoordinator[Production]):
    """Polls the production of one solar system."""

    config_entry: SunrunConfigEntry

    def __init__(self, hass: HomeAssistant, entry: SunrunConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )
        self.api = SunrunApi(
            async_get_clientsession(hass),
            Tokens(
                entry.data[CONF_ACCESS_TOKEN],
                entry.data.get(CONF_REFRESH_TOKEN),
                entry.data.get(CONF_TOKEN_EXPIRES_AT),
            ),
            entry.data[CONF_PROSPECT_ID],
            self._store_tokens,
        )
        self.first_day = _first_day(entry.data.get(CONF_PTO_DATE))
        # The time zone of the solar system, until known that of Home Assistant.
        self._tz = dt_util.get_default_time_zone()
        self._tz_name = str(self._tz)
        # Energy by (year, month), collected from all responses so far.
        self._months: dict[tuple[int, int], float] = {}
        # The day on which past years were last loaded.
        self._past_years_day: date | None = None

    @callback
    def _store_tokens(self, tokens: Tokens) -> None:
        """Save renewed tokens right away, since the old ones may stop working."""
        self.hass.config_entries.async_update_entry(
            self.config_entry, data={**self.config_entry.data, **token_data(tokens)}
        )

    async def _async_update_data(self) -> Production:
        """Fetch the current production."""
        try:
            return await self._async_fetch(dt_util.utcnow())
        except SunrunAuthError:
            raise ConfigEntryAuthFailed("Sunrun rejected the saved sign-in") from None
        except SunrunApiError as err:
            raise UpdateFailed(str(err)) from None

    async def _async_fetch(self, now: datetime) -> Production:
        """Make the requests of one poll, usually two."""
        telemetry = await self._async_get_day(now)
        if telemetry.timezone and telemetry.timezone != self._tz_name:
            self._tz_name = telemetry.timezone
            if tz := await dt_util.async_get_time_zone(telemetry.timezone):
                # The first request was for the wrong day, or for part of two days
                self._tz = tz
                telemetry = await self._async_get_day(now)

        today = now.astimezone(self._tz).date()
        this_year = await self._async_get_year(today.year)
        lifetime = None
        if await self._async_load_past_years(today):
            lifetime = sum(self._months.values())

        by_hour: dict[datetime, float] = {}
        for reading in telemetry.readings:
            if reading.energy_kwh is not None:
                hour = hour_of(reading.start)
                by_hour[hour] = by_hour.get(hour, 0.0) + reading.energy_kwh
        power_w, last_reading = _latest_power(telemetry, now)
        return Production(
            power_w=power_w,
            last_reading=last_reading,
            today=sum(by_hour.values()) if by_hour else None,
            this_month=this_year.get((today.year, today.month)),
            this_year=sum(this_year.values()) if this_year else None,
            lifetime=lifetime,
            day_start=datetime.combine(today, time.min, self._tz),
            today_by_hour=by_hour,
        )

    async def _async_get_day(self, now: datetime) -> Telemetry:
        """Get today's readings."""
        today = now.astimezone(self._tz).date()
        return await self.api.get_telemetry(INTERVAL_DAY, today, today, self._tz)

    async def _async_get_year(self, year: int) -> dict[tuple[int, int], float]:
        """Get the energy of each month of a year, which includes today's so far."""
        telemetry = await self.api.get_telemetry(
            INTERVAL_YEAR, date(year, 1, 1), date(year, 12, 31), self._tz
        )
        months = {
            (reading.start.year, reading.start.month): reading.energy_kwh
            for reading in telemetry.readings
            if reading.start.year == year and reading.energy_kwh is not None
        }
        # Home Assistant turns every change of the lifetime total into energy, so a
        # month that is missing for once must not lower it.
        if any(month[0] == year and month not in months for month in self._months):
            raise SunrunApiError("Response is incomplete")
        self._months.update(months)
        return months

    async def _async_load_past_years(self, today: date) -> bool:
        """Load past years once a day, since Sunrun may still correct them.

        Returns whether the lifetime total can be calculated.
        """
        if self.first_day is None:
            return False
        if self._past_years_day == today:
            return True
        try:
            for year in range(self.first_day.year, today.year):
                await self._async_get_year(year)
        except SunrunAuthError:
            raise
        except SunrunApiError as err:
            _LOGGER.debug("Could not load past years: %s", err)
            # Once they were loaded, the known values remain good enough.
            return self._past_years_day is not None
        self._past_years_day = today
        return True


def _latest_power(
    telemetry: Telemetry, now: datetime
) -> tuple[int | None, datetime | None]:
    """Return the latest power in W, and until when it was measured."""
    readings = telemetry.readings
    length = timedelta(minutes=15)
    if len(readings) > 1:
        length = readings[1].start - readings[0].start
    for reading in reversed(readings):
        end = reading.start + length
        if reading.power_kw is not None and end <= now:
            is_current = now - end <= MAX_POWER_AGE
            return round(reading.power_kw * 1000) if is_current else None, end
    return None, None
