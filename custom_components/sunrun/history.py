"""Hourly production history for the Energy dashboard.

The history is stored as external statistics rather than as those of a sensor, so that
energy counts in the hour in which it was produced, however late Sunrun publishes it.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import date, datetime, time, timedelta, tzinfo

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify
from homeassistant.util.unit_conversion import EnergyConverter

from .api import SunrunApiError, SunrunAuthError
from .const import CONF_PROSPECT_ID, DOMAIN
from .coordinator import SunrunConfigEntry, hour_of

_LOGGER = logging.getLogger(__name__)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
# How often to get final values, and for how many days before the last time.
REFRESH_INTERVAL = timedelta(hours=6)
CORRECTION_WINDOW = timedelta(days=7)
# The first import makes about 50 requests per year of history.
REQUEST_PAUSE = 1
MAX_ATTEMPTS = 3


def _midnight(day: date, tz: tzinfo) -> datetime:
    return dt_util.as_utc(datetime.combine(day, time.min, tz))


def _hours(day: date, tz: tzinfo) -> list[datetime]:
    """Return the hours of a day, of which there are 23 to 25."""
    start = _midnight(day, tz)
    count = (_midnight(day + DAY, tz) - start) // HOUR
    return [start + index * HOUR for index in range(count)]


class SunrunHistory:
    """Keeps the statistics up to date, starting with a complete import."""

    def __init__(self, hass: HomeAssistant, entry: SunrunConfigEntry) -> None:
        """Initialize the history."""
        self._hass = hass
        self._entry = entry
        self._coordinator = entry.runtime_data
        self.statistic_id = (
            f"{DOMAIN}:production_{slugify(entry.data[CONF_PROSPECT_ID])}"
        )
        self._task: asyncio.Task[None] | None = None
        self._refreshed: datetime | None = None
        self._has_warned = False
        # Kept until an import succeeds, so that a retry continues where it stopped.
        self._weeks: dict[date, dict[datetime, float]] = {}
        self._failures: Counter[date] = Counter()

    @callback
    def async_update(self) -> None:
        """Update in the background, unless the first import is still running."""
        if self._coordinator.first_day is None or not (
            self._coordinator.last_update_success
        ):
            return
        if self._task is None or self._task.done():
            self._task = self._entry.async_create_background_task(
                self._hass, self._async_run(), "sunrun history"
            )

    async def _async_run(self) -> None:
        try:
            await self._async_update(self._coordinator.first_day)
        except SunrunAuthError:
            # The coordinator runs into this as well and asks for a new sign-in.
            _LOGGER.debug("Could not update the history: sign-in rejected")
        except SunrunApiError as err:
            level = logging.DEBUG if self._has_warned else logging.WARNING
            _LOGGER.log(level, "Could not update the history, will retry: %s", err)
            self._has_warned = True
        else:
            self._has_warned = False

    async def _async_update(self, first_day: date) -> None:
        """Write today's hours and, every few hours, the final ones of past days."""
        now = dt_util.utcnow()
        day_start = self._coordinator.data.day_start
        today, tz = day_start.date(), day_start.tzinfo

        first = today
        is_due = self._refreshed is None or now - self._refreshed >= REFRESH_INTERVAL
        if is_due:
            last = self._refreshed or await self._async_last_hour() or now
            first = last.astimezone(tz).date() - CORRECTION_WINDOW
        total = 0.0
        if first > first_day:
            stored = await self._async_total_before(_midnight(first, tz))
            if stored is None:
                _LOGGER.info("Importing the production history, this takes a while")
                first, is_due = first_day, True
            else:
                total = stored
        first = max(first, first_day)

        final: dict[datetime, float] = {}
        rough: dict[date, float] = {}
        if is_due and first < today:
            final, rough = await self._async_get_past(first, today - DAY, tz)

        start = _midnight(first, tz)
        energy = await self._async_stored_energy(start, total)
        for day, day_total in rough.items():
            if not any(energy.get(hour) for hour in _hours(day, tz)):
                energy[dt_util.as_utc(datetime.combine(day, time(12), tz))] = day_total
        energy |= final | self._coordinator.data.today_by_hour
        if energy:
            self._write(start, total, energy)
        if is_due:
            self._refreshed = now
            self._weeks.clear()
            self._failures.clear()

    async def _async_get_past(
        self, first: date, last: date, tz: tzinfo
    ) -> tuple[dict[datetime, float], dict[date, float]]:
        """Get the energy of finished days, by hour where Sunrun has the details.

        For other days, the second result has the energy of the whole day.
        """
        daily = await self._coordinator.api.get_daily_energy(first, last, tz)
        if not daily:
            raise SunrunApiError("Response has no days")
        final: dict[datetime, float] = {}
        rough: dict[date, float] = {}
        for offset in range(0, (last - first).days + 1, 7):
            week = first + timedelta(days=offset)
            week_end = min(week + 6 * DAY, last)
            by_hour = await self._async_get_week(week, week_end, tz)
            for index in range((week_end - week).days + 1):
                day = week + index * DAY
                if day not in daily:
                    continue
                hours = {hour: by_hour.get(hour, 0.0) for hour in _hours(day, tz)}
                difference = abs(sum(hours.values()) - daily[day])
                if difference <= max(0.1, daily[day] / 100):
                    final |= hours
                else:
                    rough[day] = daily[day]
        _LOGGER.debug("Got %d days, %d without details", len(daily), len(rough))
        return final, rough

    async def _async_get_week(
        self, first: date, last: date, tz: tzinfo
    ) -> dict[datetime, float]:
        """Get the energy by hour. Empty if that failed several times."""
        if first in self._weeks:
            return self._weeks[first]
        by_hour: dict[datetime, float] = {}
        try:
            slots = await self._coordinator.api.get_slot_energy(first, last, tz)
        except SunrunAuthError:
            raise
        except SunrunApiError:
            self._failures[first] += 1
            if self._failures[first] < MAX_ATTEMPTS:
                raise
        else:
            for start, energy in slots.items():
                hour = hour_of(start)
                by_hour[hour] = by_hour.get(hour, 0.0) + energy
        self._weeks[first] = by_hour
        await asyncio.sleep(REQUEST_PAUSE)
        return by_hour

    async def _async_last_hour(self) -> datetime | None:
        """Return the latest hour in the statistics."""
        result = await get_instance(self._hass).async_add_executor_job(
            get_last_statistics, self._hass, 1, self.statistic_id, False, {"sum"}
        )
        rows = result.get(self.statistic_id)
        return dt_util.utc_from_timestamp(rows[0]["start"]) if rows else None

    async def _async_sums(
        self, start: datetime, end: datetime | None
    ) -> dict[datetime, float]:
        """Return the stored running total by hour, in chronological order."""
        result = await get_instance(self._hass).async_add_executor_job(
            statistics_during_period,
            self._hass,
            start,
            end,
            {self.statistic_id},
            "hour",
            None,
            {"sum"},
        )
        return {
            dt_util.utc_from_timestamp(row["start"]): row["sum"] or 0.0
            for row in result.get(self.statistic_id, [])
        }

    async def _async_total_before(self, start: datetime) -> float | None:
        """Return the running total at a time, or None if there is no history."""
        sums = await self._async_sums(start - 30 * DAY, start)
        return list(sums.values())[-1] if sums else None

    async def _async_stored_energy(
        self, start: datetime, total: float
    ) -> dict[datetime, float]:
        """Return the stored energy of each hour since a time."""
        energy = {}
        for hour, running_total in (await self._async_sums(start, None)).items():
            energy[hour] = running_total - total
            total = running_total
        return energy

    @callback
    def _write(
        self, start: datetime, total: float, energy: dict[datetime, float]
    ) -> None:
        """Write every hour since a time, which replaces hours already stored."""
        rows = []
        for index in range((max(energy) - start) // HOUR + 1):
            hour = start + index * HOUR
            total += energy.get(hour, 0.0)
            rows.append(StatisticData(start=hour, state=total, sum=total))
        async_add_external_statistics(
            self._hass,
            StatisticMetaData(
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name="Sunrun solar production history",
                source=DOMAIN,
                statistic_id=self.statistic_id,
                unit_class=EnergyConverter.UNIT_CLASS,
                unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            ),
            rows,
        )
