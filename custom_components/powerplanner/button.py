"""Sizing mode: a button to recompute the battery sizing now (it also runs weekly)."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PowerplannerConfigEntry
from .const import DOMAIN
from .sensor import device_info
from .sizing_coordinator import SizingCoordinator


async def async_setup_entry(hass: HomeAssistant, entry: PowerplannerConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([SizingRunButton(entry.runtime_data, entry)])


class SizingRunButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "sizing_run"
    _attr_icon = "mdi:calculator-variant"

    def __init__(self, coordinator: SizingCoordinator, entry: PowerplannerConfigEntry) -> None:
        self.coordinator = coordinator
        self._attr_unique_id = f"{entry.entry_id}_sizing_run"
        self.entity_id = f"button.{DOMAIN}_sizing_run"
        self._attr_device_info = device_info(entry)

    async def async_press(self) -> None:
        self.coordinator.config_entry.async_create_background_task(
            self.hass, self.coordinator.async_run(), f"{DOMAIN} sizing")
