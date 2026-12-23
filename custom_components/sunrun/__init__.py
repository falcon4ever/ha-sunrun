"""The Sunrun integration."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import SunrunConfigEntry, SunrunCoordinator
from .history import SunrunHistory

PLATFORMS = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: SunrunConfigEntry) -> bool:
    """Set up Sunrun from a config entry."""
    coordinator = SunrunCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    history = SunrunHistory(hass, entry)
    entry.async_on_unload(coordinator.async_add_listener(history.async_update))
    history.async_update()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SunrunConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
