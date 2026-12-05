"""Powerplanner: price-driven home battery planner with reasons (shadow mode in v0.1).

Thin HA layer. All decisions live in `core/`, which never imports homeassistant.
v0.1 is shadow-only: it reads entities, plans and explains, and never writes to a device.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.storage import Store

from .connectors.presets import MARSTEK_SOC, marstek_battery, marstek_control
from .const import (CONF_BATTERIES, CONF_ENTRY_MODE, CONF_OPERATING_MODE, CONF_PRICE_SOURCE, CONF_PRICES_ARE,
                    CONF_TARIFF_MODE, DEFAULTS, DOMAIN, ENTRY_SIZING, LIVE_KEYS, PRICE_SOURCE_TIBBER,
                    STORAGE_VERSION)
from .coordinator import PowerplannerCoordinator
from .sizing_coordinator import SizingCoordinator

PLATFORMS = [Platform.SENSOR, Platform.SELECT, Platform.NUMBER]
SIZING_PLATFORMS = [Platform.SENSOR, Platform.BUTTON]


def is_sizing(entry: ConfigEntry) -> bool:
    return entry.data.get(CONF_ENTRY_MODE) == ENTRY_SIZING

type PowerplannerConfigEntry = ConfigEntry[PowerplannerCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: PowerplannerConfigEntry) -> bool:
    if is_sizing(entry):
        sizing = SizingCoordinator(hass, entry)
        await sizing.async_load()
        entry.runtime_data = sizing
        await hass.config_entries.async_forward_entry_setups(entry, SIZING_PLATFORMS)
        sizing.start_schedule()
        entry.async_on_unload(entry.add_update_listener(_async_reload))
        return True
    coordinator = PowerplannerCoordinator(hass, entry)
    await coordinator.async_load()
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    coordinator.start_schedule()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    async def _on_stop(_event: Event) -> None:
        # Never leave a forcible charge/discharge running while HA is down (CLAUDE.md section 7).
        if coordinator.cfg.get(CONF_OPERATING_MODE) == "active":
            await coordinator.async_stop_control()
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop))
    return True


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: PowerplannerConfigEntry) -> bool:
    if is_sizing(entry):
        return await hass.config_entries.async_unload_platforms(entry, SIZING_PLATFORMS)
    coordinator = entry.runtime_data
    if coordinator.cfg.get(CONF_OPERATING_MODE) == "active":
        await coordinator.async_stop_control()
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        await coordinator.async_shutdown_store()
    return ok


async def _async_options_updated(hass: HomeAssistant, entry: PowerplannerConfigEntry) -> None:
    """Knobs changed by the config entities apply live; anything else reloads the integration."""
    coordinator = entry.runtime_data
    new = {**DEFAULTS, **entry.data, **entry.options}
    changed = {k for k in set(new) | set(coordinator.cfg) if new.get(k) != coordinator.cfg.get(k)}
    if changed and changed <= LIVE_KEYS:
        was_active = coordinator.cfg.get(CONF_OPERATING_MODE) == "active"
        coordinator.apply_live_options(new)
        if was_active and new.get(CONF_OPERATING_MODE) != "active":
            await coordinator.async_stop_control()
        await coordinator.async_refresh()
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """v1 (single battery, export_mode) -> v2 (battery list, tariff_mode) -> v3 (Marstek read-back
    limits and control entities)."""
    if entry.version > 3:
        return False
    if entry.version == 1:
        d = dict(entry.data)
        soc = d.pop("soc_entity", None)
        m = MARSTEK_SOC.match(soc or "")
        battery = marstek_battery(m.group(1)) if m else {
            "name": "Battery", "soc": soc, "power": d.get("battery_power_entity"),
            "invert": d.get("battery_power_invert", False), "capacity_kwh": d.get("capacity_kwh"),
            "max_charge_entity": d.get("max_charge_entity"), "max_discharge_entity": d.get("max_discharge_entity"),
            "max_charge_w": d.get("max_charge_w"), "max_discharge_w": d.get("max_discharge_w"),
            "charge_counter": d.get("battery_charge_counter"),
            "discharge_counter": d.get("battery_discharge_counter"),
        }
        for k in ("battery_power_entity", "battery_power_invert", "capacity_kwh", "max_charge_entity",
                  "max_discharge_entity", "max_charge_w", "max_discharge_w", "battery_charge_counter",
                  "battery_discharge_counter"):
            d.pop(k, None)
        d[CONF_BATTERIES] = [battery] if soc else []
        d[CONF_TARIFF_MODE] = {"tariff": "nl_auto", "equal": "equal", "zero": "zero"}.get(
            d.pop("export_mode", "tariff"), "nl_auto")
        if d.get(CONF_PRICE_SOURCE) == PRICE_SOURCE_TIBBER:
            d[CONF_PRICES_ARE] = "all_in"  # v1 allowed "market" for Tibber: prices were taxed twice
        hass.config_entries.async_update_entry(entry, data=d, version=2)
        # The v1 stored-cost tracker may hold double-taxed prices: start it fresh.
        await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}").async_remove()
    if entry.version == 2:
        d = dict(entry.data)
        units = []
        for b in d.get(CONF_BATTERIES) or []:
            m = MARSTEK_SOC.match(str(b.get("soc") or ""))
            if m:  # limits from the register read-back, plus the control entities
                b = {**b, **{k: v for k, v in marstek_battery(m.group(1)).items()
                             if k in ("max_charge_entity", "max_discharge_entity")},
                     "control": marstek_control(m.group(1))}
            units.append(b)
        d[CONF_BATTERIES] = units
        hass.config_entries.async_update_entry(entry, data=d, version=3)
    return True
