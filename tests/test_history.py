"""The hourly history for the Energy dashboard."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from homeassistant.components.recorder.statistics import (
    list_statistic_ids,
    statistics_during_period,
)
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from .conftest import NOW, SITE, TZ, setup

STATISTIC = f"sunrun:production_{SITE}"
START = datetime(2024, 5, 10, tzinfo=TZ)
PAST_DAYS = (NOW.date() - START.date()).days


@pytest.fixture(autouse=True)
def _finished_days(gateway):
    """Let each finished day have 8 kWh, from 10:00 to 11:30."""
    for index in range(PAST_DAYS):
        day = START.date() + timedelta(days=index)
        gateway.final[day] = {
            at(day, 10) + timedelta(minutes=15 * slot): energy
            for slot, energy in enumerate((1.0, 1.0, 1.0, 1.0, 2.0, 2.0))
        }


async def settle(hass):
    """Wait for the import and the database."""
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)


async def energy(hass, recorder):
    """Return the stored energy by local hour."""
    result = await recorder.async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.as_utc(START - timedelta(days=60)),
        None,
        {STATISTIC},
        "hour",
        None,
        {"change"},
    )
    return {
        dt_util.utc_from_timestamp(row["start"]).astimezone(TZ): row["change"]
        for row in result.get(STATISTIC, [])
    }


async def energy_by_day(hass, recorder):
    """Return the stored energy by local day."""
    days = {}
    for hour, value in (await energy(hass, recorder)).items():
        days[hour.date()] = days.get(hour.date(), 0) + value
    return days


def at(day: date, hour: int) -> datetime:
    """Return a local time."""
    return datetime(day.year, day.month, day.day, hour, tzinfo=TZ)


def today(gateway) -> float:
    """Return today's energy in the fixture."""
    rows = gateway.day["data"]["timeSeries"]
    return sum(row["ENERGY_PRODUCTION"] or 0 for row in rows)


@pytest.mark.usefixtures("no_secrets")
async def test_first_import(hass, recorder_mock, gateway, make_entry):
    """Everything since the start is stored in the hour in which it was produced."""
    await setup(hass, make_entry())
    await settle(hass)
    stored = await energy(hass, recorder_mock)
    assert min(stored) == START
    assert max(stored) == at(NOW.date(), 12)
    assert sum(stored.values()) == pytest.approx(PAST_DAYS * 8 + today(gateway))
    # In winter, in summer, and on both days with a time change
    for day in (
        date(2025, 1, 15),
        date(2025, 7, 15),
        date(2026, 3, 8),
        date(2026, 11, 1),
    ):
        assert stored[at(day, 10)] == pytest.approx(4)
        assert stored[at(day, 11)] == pytest.approx(4)
        assert stored[at(day, 12)] == pytest.approx(0)

    (metadata,) = await recorder_mock.async_add_executor_job(
        list_statistic_ids, hass, {STATISTIC}
    )
    assert metadata["has_sum"]
    assert metadata["statistics_unit_of_measurement"] == "kWh"
    assert len(gateway.calls("site-production-daily")) == 1
    assert len(gateway.calls("site-production-minute")) == -(-PAST_DAYS // 7)
    query = gateway.calls("site-production-minute")[0][1].query
    assert query["startDate"] == "2024-05-10T00:00:00.000-06:00"
    assert query["endDate"] == "2024-05-16T23:59:59.999-06:00"


async def test_new_readings(hass, recorder_mock, gateway, make_entry, poll):
    """A normal poll adds today's readings without further requests."""
    entry = make_entry()
    await setup(hass, entry)
    await settle(hass)
    before = await energy(hass, recorder_mock)
    count = len(gateway.calls("site-production"))

    row = gateway.day["data"]["timeSeries"][51]
    assert row["timestamp"].startswith("2026-12-23T12:45")
    row["ENERGY_PRODUCTION"], row["POWER_PRODUCTION"] = 0.5, 2.0
    await poll(entry, timedelta(minutes=15))
    await settle(hass)
    after = await energy(hass, recorder_mock)
    hour = at(NOW.date(), 12)
    assert after.pop(hour) == pytest.approx(before.pop(hour) + 0.5)
    assert after == pytest.approx(before)
    assert len(gateway.calls("site-production")) == count


async def test_final_values_replace_provisional(
    hass, recorder_mock, gateway, make_entry, poll
):
    """The day after, only the last days are fetched and nothing counts twice."""
    entry = make_entry(expires_in=None)
    await setup(hass, entry)
    await settle(hass)
    count = len(gateway.calls("site-production-minute"))

    # Sunrun has no final values for the 23rd yet
    for row in gateway.day["data"]["timeSeries"]:
        row["timestamp"] = row["timestamp"].replace("12-23", "12-24")
        row["ENERGY_PRODUCTION"] = None
    provisional = (await energy_by_day(hass, recorder_mock))[NOW.date()]
    await poll(entry, timedelta(days=1))
    await settle(hass)
    days = await energy_by_day(hass, recorder_mock)
    assert days[NOW.date()] == pytest.approx(provisional) != 8

    # Then it has them, along with a correction of an earlier day
    gateway.final[NOW.date()] = {at(NOW.date(), 9): 5.0}
    gateway.final[date(2026, 12, 20)] = {at(date(2026, 12, 20), 13): 7.0}
    await poll(entry, timedelta(hours=6))
    await settle(hass)
    days = await energy_by_day(hass, recorder_mock)
    assert days[NOW.date()] == pytest.approx(5)
    assert days[date(2026, 12, 20)] == pytest.approx(7)
    assert sum(days.values()) == pytest.approx(PAST_DAYS * 8 - 1 + 5)
    hours = await energy(hass, recorder_mock)
    assert hours[at(date(2026, 12, 20), 10)] == pytest.approx(0)
    assert hours[at(date(2026, 12, 20), 13)] == pytest.approx(7)
    assert len(gateway.calls("site-production-minute")) <= count + 4


async def test_restart_continues(hass, recorder_mock, gateway, make_entry, freezer):
    """After a longer break, the gap is filled without a new import."""
    entry = make_entry(expires_in=None)
    await setup(hass, entry)
    await settle(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    count = len(gateway.calls("site-production-minute"))

    for index in range(20):
        day = NOW.date() + timedelta(days=index)
        gateway.final[day] = {at(day, 10): 3.0}
    gateway.months[2027, 1] = 1.0
    for row in gateway.day["data"]["timeSeries"]:
        row["ENERGY_PRODUCTION"] = row["POWER_PRODUCTION"] = None
    freezer.tick(timedelta(days=20))
    await setup(hass, entry)
    await settle(hass)
    days = await energy_by_day(hass, recorder_mock)
    assert sum(days.values()) == pytest.approx(PAST_DAYS * 8 + 20 * 3)
    assert days[date(2027, 1, 5)] == pytest.approx(3)
    assert len(gateway.calls("site-production-minute")) == count + 4


async def test_days_without_details(hass, recorder_mock, gateway, make_entry):
    """Such days count at noon, so that totals remain right."""
    day = date(2024, 6, 1)
    gateway.without_details = {day}
    await setup(hass, make_entry())
    await settle(hass)
    stored = await energy(hass, recorder_mock)
    assert stored[at(day, 12)] == pytest.approx(8)
    assert stored[at(day, 10)] == pytest.approx(0)
    assert sum(stored.values()) == pytest.approx(PAST_DAYS * 8 + today(gateway))


async def test_known_details_are_kept(hass, recorder_mock, gateway, make_entry, poll):
    """Details that go missing later do not replace hours by a daily value."""
    entry = make_entry(expires_in=None)
    await setup(hass, entry)
    await settle(hass)
    before = await energy(hass, recorder_mock)
    gateway.without_details = set(gateway.final)
    await poll(entry, timedelta(hours=7))
    await settle(hass)
    assert await energy(hass, recorder_mock) == pytest.approx(before)


@pytest.mark.usefixtures("no_secrets")
async def test_import_continues_after_outage(
    hass, recorder_mock, gateway, make_entry, poll, caplog
):
    """Nothing is stored until all is there, and finished weeks are not repeated."""
    gateway.override = {"minute/9000001?startDate=2025-02": 500}
    entry = make_entry()
    await setup(hass, entry)
    await settle(hass)
    assert not await energy(hass, recorder_mock)
    assert hass.states.get("sensor.sunrun_solar_system_production_today")
    await poll(entry, timedelta(minutes=15))
    await settle(hass)
    assert caplog.text.count("Could not update the history, will retry") == 2
    assert (
        len(
            [r for r in caplog.records if r.levelname == "WARNING" and "retry" in r.msg]
        )
        == 1
    )

    gateway.override = {}
    await poll(entry, timedelta(minutes=15))
    await settle(hass)
    stored = await energy(hass, recorder_mock)
    assert sum(stored.values()) == pytest.approx(PAST_DAYS * 8 + today(gateway))
    assert len(gateway.calls("site-production-minute")) == -(-PAST_DAYS // 7) + 2


async def test_week_that_always_fails(hass, recorder_mock, gateway, make_entry, poll):
    """After several attempts, daily values have to do."""
    gateway.override = {"minute/9000001?startDate=2024-05-10": 500}
    entry = make_entry()
    await setup(hass, entry)
    await settle(hass)
    for _ in range(2):
        assert not await energy(hass, recorder_mock)
        await poll(entry, timedelta(minutes=15))
        await settle(hass)
    stored = await energy(hass, recorder_mock)
    assert stored[at(START.date(), 12)] == pytest.approx(8)
    assert sum(stored.values()) == pytest.approx(PAST_DAYS * 8 + today(gateway))


@pytest.mark.parametrize("problem", [500, [], {}, [{"timestamp": "x"}]])
async def test_no_daily_values(hass, recorder_mock, gateway, make_entry, problem):
    """The sensors work without the history."""
    gateway.override = {"site-production-daily": problem}
    await setup(hass, make_entry())
    await settle(hass)
    assert not await energy(hass, recorder_mock)
    state = hass.states.get("sensor.sunrun_solar_system_lifetime_production")
    assert float(state.state) > 0


async def test_unknown_start_date(hass, recorder_mock, gateway, make_entry):
    """Without a start date there is no history."""
    await setup(hass, make_entry(pto_date=None))
    await settle(hass)
    assert not gateway.calls("site-production")


async def test_first_day_of_a_new_system(hass, recorder_mock, gateway, make_entry):
    """There are no finished days yet."""
    await setup(hass, make_entry(pto_date="2026-12-23"))
    await settle(hass)
    assert not gateway.calls("site-production")
    stored = await energy(hass, recorder_mock)
    assert sum(stored.values()) == pytest.approx(today(gateway))
