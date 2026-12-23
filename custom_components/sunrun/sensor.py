"""Sensors of the Sunrun integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_PROSPECT_ID, DOMAIN
from .coordinator import Production, SunrunConfigEntry, SunrunCoordinator

# The coordinator makes all requests.
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class SunrunSensorDescription(SensorEntityDescription):
    """Describes a sensor."""

    value: Callable[[Production], float | datetime | None]
    # When the energy started from zero, if it does so regularly.
    last_reset: Callable[[Production], datetime] | None = None


def _energy(
    key: str,
    value: Callable[[Production], float | None],
    last_reset: Callable[[Production], datetime] | None = None,
) -> SunrunSensorDescription:
    return SunrunSensorDescription(
        key=key,
        translation_key=key,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        # Not TOTAL_INCREASING, because Sunrun corrects recent days slightly
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=1,
        value=value,
        last_reset=last_reset,
    )


# The keys are part of the unique IDs. The first three are those of
# walljm/homesite-integration-sunrun, so that its entities carry over.
SENSORS = (
    SunrunSensorDescription(
        key="current_power",
        translation_key="current_power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda production: production.power_w,
    ),
    _energy(
        "daily_production",
        lambda production: production.today,
        lambda production: production.day_start,
    ),
    _energy("lifetime_production", lambda production: production.lifetime),
    _energy(
        "production_this_month",
        lambda production: production.this_month,
        lambda production: production.day_start.replace(day=1),
    ),
    _energy(
        "production_this_year",
        lambda production: production.this_year,
        lambda production: production.day_start.replace(month=1, day=1),
    ),
    SunrunSensorDescription(
        key="last_reading",
        translation_key="last_reading",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda production: production.last_reading,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SunrunConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the sensors."""
    async_add_entities(SunrunSensor(entry, description) for description in SENSORS)


class SunrunSensor(CoordinatorEntity[SunrunCoordinator], SensorEntity):
    """A value of the solar system."""

    _attr_has_entity_name = True
    entity_description: SunrunSensorDescription

    def __init__(
        self, entry: SunrunConfigEntry, description: SunrunSensorDescription
    ) -> None:
        """Initialize the sensor."""
        super().__init__(entry.runtime_data)
        self.entity_description = description
        prospect_id = entry.data[CONF_PROSPECT_ID]
        self._attr_unique_id = f"{prospect_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, prospect_id)},
            name="Sunrun Solar System",
            manufacturer="Sunrun",
            entry_type=DeviceEntryType.SERVICE,
        )

    @property
    def native_value(self) -> float | datetime | None:
        """Return the value."""
        value = self.entity_description.value(self.coordinator.data)
        return round(value, 3) if isinstance(value, float) else value

    @property
    def last_reset(self) -> datetime | None:
        """Return when the energy started from zero."""
        if self.entity_description.last_reset is None:
            return None
        return self.entity_description.last_reset(self.coordinator.data)
