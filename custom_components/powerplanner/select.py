"""Configuration selects: operating mode (shadow / active) and controller response."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PowerplannerConfigEntry
from .const import (CONF_ETA_SOURCE, CONF_OPERATING_MODE, CONF_RESPONSE, DOMAIN, ETA_SOURCES, OPERATING_MODES,
                    RESPONSES)
from .coordinator import PowerplannerCoordinator
from .sensor import device_info


class OptionSelect(SelectEntity):
    """A knob stored in the config entry options; changes apply live (no reload)."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: PowerplannerCoordinator, key: str, options: list[str], icon: str) -> None:
        self.coordinator = coordinator
        self._key = key
        self._attr_options = options
        self._attr_translation_key = key
        self._attr_icon = icon
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self.entity_id = f"select.{DOMAIN}_{key}"
        self._attr_device_info = device_info(entry)

    @property
    def current_option(self) -> str | None:
        return str(self.coordinator.cfg.get(self._key))

    async def async_select_option(self, option: str) -> None:
        entry = self.coordinator.config_entry
        self.hass.config_entries.async_update_entry(entry, options={**entry.options, self._key: option})
        self.async_write_ha_state()


async def async_setup_entry(hass: HomeAssistant, entry: PowerplannerConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    c = entry.runtime_data
    async_add_entities([
        OptionSelect(c, CONF_OPERATING_MODE, OPERATING_MODES, "mdi:steering"),
        OptionSelect(c, CONF_RESPONSE, RESPONSES, "mdi:speedometer"),
        OptionSelect(c, CONF_ETA_SOURCE, ETA_SOURCES, "mdi:sync"),
    ])
