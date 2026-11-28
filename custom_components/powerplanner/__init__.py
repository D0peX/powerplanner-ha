"""Powerplanner: price-driven home battery planner with reasons (shadow mode in v0.1).

Thin HA layer. All decisions live in `core/`, which never imports homeassistant.
v0.1 is shadow-only: it reads entities, plans and explains, and never writes to a device.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import PowerplannerCoordinator

PLATFORMS = [Platform.SENSOR]

type PowerplannerConfigEntry = ConfigEntry[PowerplannerCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: PowerplannerConfigEntry) -> bool:
    coordinator = PowerplannerCoordinator(hass, entry)
    await coordinator.async_load()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    coordinator.start_schedule()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PowerplannerConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        await entry.runtime_data.async_shutdown_store()
    return ok


async def _async_reload(hass: HomeAssistant, entry: PowerplannerConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
