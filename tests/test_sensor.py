"""Values of the sensors."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState

from .conftest import TZ, fixture, setup

PREFIX = "sensor.sunrun_solar_system_"
POWER, TODAY, MONTH, YEAR, LIFETIME, LAST_READING = (
    f"{PREFIX}{name}"
    for name in (
        "current_power",
        "production_today",
        "production_this_month",
        "production_this_year",
        "lifetime_production",
        "last_reading",
    )
)
PAST = 8 * 10.0 + 12 * 20.0
THIS_YEAR = 7800.0


def value(hass, entity_id):
    """Return the state as a number."""
    return float(hass.states.get(entity_id).state)


def rows(gateway):
    """Return today's readings."""
    return gateway.day["data"]["timeSeries"]


async def test_values(hass, gateway, make_entry):
    """All values follow from the responses."""
    entry = make_entry()
    await setup(hass, entry)
    filled = [row for row in rows(gateway) if row["POWER_PRODUCTION"] is not None]
    assert len(filled) == 51
    assert value(hass, POWER) == round(filled[-1]["POWER_PRODUCTION"] * 1000) > 0
    energy = sum(row["ENERGY_PRODUCTION"] for row in filled)
    assert value(hass, TODAY) == pytest.approx(energy, abs=0.001)
    assert value(hass, MONTH) == 1200
    assert value(hass, YEAR) == THIS_YEAR
    assert value(hass, LIFETIME) == THIS_YEAR + PAST
    # The last slot starts at 12:30 and ends at 12:45
    assert hass.states.get(LAST_READING).state == "2026-12-23T19:45:00+00:00"
    assert len(hass.states.async_entity_ids("sensor")) == 6


async def test_statistics_metadata(hass, gateway, make_entry):
    """Energy can go down, and resets are announced in the system's time zone."""
    await setup(hass, make_entry())
    for entity_id, last_reset in (
        (TODAY, "2026-12-23T00:00:00-07:00"),
        (MONTH, "2026-12-01T00:00:00-07:00"),
        (YEAR, "2026-01-01T00:00:00-07:00"),
        (LIFETIME, None),
    ):
        attributes = hass.states.get(entity_id).attributes
        assert attributes["state_class"] == "total"
        assert attributes["unit_of_measurement"] == "kWh"
        assert attributes.get("last_reset") == last_reset
    assert hass.states.get(POWER).attributes["unit_of_measurement"] == "W"


async def test_time_zone_of_the_system(hass, gateway, make_entry, poll):
    """Days are those of the solar system, not of Home Assistant."""
    await hass.config.async_set_time_zone("Pacific/Auckland")
    entry = make_entry()
    await setup(hass, entry)
    first, second = gateway.calls("interval=n-minutes")
    assert first[1].query["startDate"] == "2026-12-24T00:00:00.000+13:00"
    assert second[1].query["startDate"] == "2026-12-23T00:00:00.000-07:00"
    assert second[1].query["endDate"] == "2026-12-23T23:59:59.999-07:00"
    await poll(entry)
    assert len(gateway.calls("interval=n-minutes")) == 3


async def test_day_with_time_change(hass, gateway, make_entry, freezer):
    """Each end of the day has its own offset."""
    freezer.move_to(datetime(2026, 11, 1, 12, tzinfo=TZ))
    gateway.months[2026, 12] = None
    await setup(hass, make_entry(expires_in=None))
    query = gateway.calls("interval=n-minutes")[-1][1].query
    assert query["startDate"] == "2026-11-01T00:00:00.000-06:00"
    assert query["endDate"] == "2026-11-01T23:59:59.999-07:00"


async def test_old_reading_is_not_current_power(hass, gateway, make_entry, poll):
    """Power becomes unknown when Sunrun stops getting data."""
    entry = make_entry()
    await setup(hass, entry)
    await poll(entry, timedelta(minutes=55))
    assert value(hass, POWER) > 0
    await poll(entry, timedelta(minutes=10))
    assert hass.states.get(POWER).state == "unknown"
    assert value(hass, TODAY) > 0
    assert hass.states.get(LAST_READING).state == "2026-12-23T19:45:00+00:00"


async def test_unfinished_slot_is_ignored(hass, gateway, make_entry, freezer):
    """The average of a slot is only known once it is over."""
    freezer.move_to(datetime(2026, 12, 23, 12, 40, tzinfo=TZ))
    await setup(hass, make_entry())
    assert hass.states.get(LAST_READING).state == "2026-12-23T19:30:00+00:00"


async def test_no_readings_yet(hass, gateway, make_entry, freezer):
    """Just after midnight all slots are empty."""
    freezer.move_to(datetime(2026, 12, 23, 0, 5, tzinfo=TZ))
    for row in rows(gateway):
        row["ENERGY_PRODUCTION"] = row["POWER_PRODUCTION"] = None
    await setup(hass, make_entry())
    for entity_id in (POWER, TODAY, LAST_READING):
        assert hass.states.get(entity_id).state == "unknown"
    assert value(hass, LIFETIME) == THIS_YEAR + PAST


async def test_lifetime_over_new_year(hass, gateway, make_entry, poll):
    """The total neither drops nor counts anything twice, even in an outage."""
    entry = make_entry(expires_in=None)
    await setup(hass, entry)
    before = value(hass, LIFETIME)

    gateway.override = {"startDate=2026": 500}
    await poll(entry, timedelta(days=9))
    assert value(hass, LIFETIME) == before
    assert hass.states.get(YEAR).state == "unknown"

    gateway.override = {}
    gateway.months[2026, 12] += 5  # Late correction of the past year
    gateway.months[2027, 1] = 3.0
    await poll(entry, timedelta(minutes=15))
    assert value(hass, LIFETIME) == before + 8
    assert value(hass, YEAR) == value(hass, MONTH) == 3


async def test_past_years_are_loaded_once_a_day(hass, gateway, make_entry, poll):
    """A normal poll makes two requests."""
    entry = make_entry(expires_in=None)
    await setup(hass, entry)
    count = len(gateway.calls("telemetry"))
    await poll(entry, timedelta(minutes=15))
    assert len(gateway.calls("telemetry")) == count + 2
    await poll(entry, timedelta(days=1))
    assert len(gateway.calls("telemetry")) == count + 2 + 4


async def test_past_years_unavailable(hass, gateway, make_entry, poll):
    """An incomplete lifetime total is not shown, the rest is."""
    gateway.override = {"startDate=2024": 500}
    entry = make_entry()
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get(LIFETIME).state == "unknown"
    assert value(hass, YEAR) == THIS_YEAR
    gateway.override = {}
    await poll(entry)
    assert value(hass, LIFETIME) == THIS_YEAR + PAST


@pytest.mark.parametrize("pto_date", [None, "soon"])
async def test_unknown_start_date(hass, gateway, make_entry, pto_date):
    """Without a start date there is no lifetime total."""
    await setup(hass, make_entry(pto_date=pto_date))
    assert hass.states.get(LIFETIME).state == "unknown"
    assert value(hass, YEAR) == THIS_YEAR


async def test_incomplete_year_does_not_lower_lifetime(hass, gateway, make_entry, poll):
    """A month that goes missing would look like negative energy."""
    entry = make_entry()
    await setup(hass, entry)
    kept = gateway.months[2026, 6]
    gateway.months[2026, 6] = None
    await poll(entry)
    assert hass.states.get(LIFETIME).state == "unavailable"
    gateway.months[2026, 6] = kept
    await poll(entry)
    assert value(hass, LIFETIME) == THIS_YEAR + PAST


async def test_small_correction_is_accepted(hass, gateway, make_entry, poll):
    """Sunrun replaces provisional readings by final ones that can be lower."""
    entry = make_entry()
    await setup(hass, entry)
    gateway.months[2026, 12] -= 0.1
    await poll(entry)
    assert value(hass, LIFETIME) == pytest.approx(THIS_YEAR + PAST - 0.1)


async def test_unload(hass, gateway, make_entry):
    """The entry can be unloaded."""
    entry = make_entry()
    await setup(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


def test_fixture_is_like_the_capture():
    """The day has a slot per quarter hour, and future ones are empty."""
    slots = fixture("telemetry_day")["data"]["timeSeries"]
    assert len(slots) == 96
    assert slots[0]["timestamp"] < slots[-1]["timestamp"]
    assert slots[-1]["ENERGY_PRODUCTION"] is None
