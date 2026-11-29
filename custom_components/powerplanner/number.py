"""Configuration numbers: the economic knobs, changed live from the device page."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PowerplannerConfigEntry
from .const import CONF_ETA_RT, CONF_MIN_MARGIN_CT, CONF_WEAR_CT, CONF_WINDOW_TOL_CT, DOMAIN
from .coordinator import PowerplannerCoordinator
from .sensor import device_info

KNOBS = (
    # key, min, max, step, unit, icon
    (CONF_MIN_MARGIN_CT, 0.0, 30.0, 0.1, "ct/kWh", "mdi:cash-check"),
    (CONF_WINDOW_TOL_CT, 0.0, 10.0, 0.1, "ct/kWh", "mdi:arrow-expand-horizontal"),
    (CONF_WEAR_CT, 0.0, 30.0, 0.1, "ct/kWh", "mdi:battery-heart-variant"),
    (CONF_ETA_RT, 0.5, 1.0, 0.005, None, "mdi:sync"),
)


class OptionNumber(NumberEntity):
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator: PowerplannerCoordinator, key: str, lo: float, hi: float,
                 step: float, unit: str | None, icon: str) -> None:
        self.coordinator = coordinator
        self._key = key
        self._attr_native_min_value, self._attr_native_max_value, self._attr_native_step = lo, hi, step
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        self._attr_translation_key = key
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self.entity_id = f"number.{DOMAIN}_{key}"
        self._attr_device_info = device_info(entry)

    @property
    def native_value(self) -> float | None:
        v = self.coordinator.cfg.get(self._key)
        return None if v is None else float(v)

    async def async_set_native_value(self, value: float) -> None:
        entry = self.coordinator.config_entry
        self.hass.config_entries.async_update_entry(entry, options={**entry.options, self._key: value})
        self.async_write_ha_state()


async def async_setup_entry(hass: HomeAssistant, entry: PowerplannerConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    c = entry.runtime_data
    async_add_entities([OptionNumber(c, *k) for k in KNOBS])
