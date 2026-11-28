"""Config flow: pick entities per signal (connector-agnostic), then the economic knobs.

Steps: prices -> battery -> grid -> solar -> economics. The options flow edits solar and
economics later without re-selecting entities. Every knob has a documented default.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.selector import (BooleanSelector, EntitySelector, EntitySelectorConfig,
                                            NumberSelector, NumberSelectorConfig, NumberSelectorMode,
                                            SelectSelector, SelectSelectorConfig, SelectSelectorMode,
                                            TextSelector)

from .const import (
    CONF_CAPACITY_KWH, CONF_CHARGE_COUNTER, CONF_DISCHARGE_COUNTER, CONF_DOD, CONF_ETA_RT,
    CONF_EXPORT_COUNTERS, CONF_EXPORT_MODE, CONF_EXPORT_POWER, CONF_FALLBACK_LOAD_W,
    CONF_IMPORT_COUNTERS, CONF_IMPORT_POWER, CONF_MAX_CHARGE_ENTITY, CONF_MAX_CHARGE_W,
    CONF_MAX_DISCHARGE_ENTITY, CONF_MAX_DISCHARGE_W, CONF_MAX_SOC, CONF_MIN_MARGIN_CT, CONF_MIN_SOC,
    CONF_POWER_ENTITY, CONF_POWER_INVERT, CONF_PRICE_ATTR_TODAY, CONF_PRICE_ATTR_TOMORROW,
    CONF_PRICE_ENTITY, CONF_PRICE_SOURCE, CONF_PRICES_ARE, CONF_PURCHASE_PRICE, CONF_PV_P90_FRACTION,
    CONF_SAFE_MODE, CONF_SOC_ENTITY, CONF_SOLAR_PEAK_TODAY, CONF_SOLAR_PEAK_TOMORROW,
    CONF_SOLAR_TODAY_REMAINING, CONF_SOLAR_TOMORROW, CONF_TIBBER_HOME, CONF_WARRANTY_CYCLES,
    CONF_WEAR_CT, DEFAULTS, DOMAIN, PRICE_SOURCE_ATTRIBUTES, PRICE_SOURCE_TIBBER,
)


SOLAR_OPTIONAL = (CONF_SOLAR_TODAY_REMAINING, CONF_SOLAR_TOMORROW, CONF_SOLAR_PEAK_TODAY,
                  CONF_SOLAR_PEAK_TOMORROW)


def _num(lo: float, hi: float, step: float, unit: str | None = None) -> NumberSelector:
    cfg: dict[str, Any] = {"min": lo, "max": hi, "step": step, "mode": NumberSelectorMode.BOX}
    if unit:
        cfg["unit_of_measurement"] = unit
    return NumberSelector(NumberSelectorConfig(**cfg))


def _select(options: list[str], key: str) -> SelectSelector:
    return SelectSelector(SelectSelectorConfig(options=options, translation_key=key,
                                               mode=SelectSelectorMode.DROPDOWN))


def _ent(domain: str | list[str], device_class: str | None = None, multiple: bool = False) -> EntitySelector:
    cfg: dict[str, Any] = {"domain": domain, "multiple": multiple}
    if device_class:
        cfg["device_class"] = device_class
    return EntitySelector(EntitySelectorConfig(**cfg))


def _opt(key: str, current: dict[str, Any]) -> vol.Optional:
    """Optional field pre-filled with the current value (no default: may be cleared)."""
    val = current.get(key)
    return vol.Optional(key, description={"suggested_value": val} if val not in (None, "", []) else None)


def _req(key: str, current: dict[str, Any]) -> vol.Required:
    return vol.Required(key, default=current.get(key, DEFAULTS.get(key)))


def prices_schema(c: dict[str, Any]) -> vol.Schema:
    return vol.Schema({
        _req(CONF_PRICE_SOURCE, c): _select([PRICE_SOURCE_TIBBER, PRICE_SOURCE_ATTRIBUTES], CONF_PRICE_SOURCE),
        _opt(CONF_TIBBER_HOME, c): TextSelector(),
        _opt(CONF_PRICE_ENTITY, c): _ent("sensor"),
        _req(CONF_PRICE_ATTR_TODAY, c): TextSelector(),
        _req(CONF_PRICE_ATTR_TOMORROW, c): TextSelector(),
        _req(CONF_PRICES_ARE, c): _select(["all_in", "market"], CONF_PRICES_ARE),
        _req(CONF_EXPORT_MODE, c): _select(["tariff", "equal", "zero"], CONF_EXPORT_MODE),
    })


def battery_schema(c: dict[str, Any]) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_SOC_ENTITY, default=c.get(CONF_SOC_ENTITY, vol.UNDEFINED)): _ent("sensor", "battery"),
        vol.Required(CONF_POWER_ENTITY, default=c.get(CONF_POWER_ENTITY, vol.UNDEFINED)): _ent("sensor", "power"),
        _req(CONF_POWER_INVERT, c): BooleanSelector(),
        _req(CONF_CAPACITY_KWH, c): _num(0.5, 100, 0.01, "kWh"),
        _opt(CONF_MAX_CHARGE_ENTITY, c): _ent(["number", "sensor"]),
        _opt(CONF_MAX_DISCHARGE_ENTITY, c): _ent(["number", "sensor"]),
        _req(CONF_MAX_CHARGE_W, c): _num(0, 20000, 1, "W"),
        _req(CONF_MAX_DISCHARGE_W, c): _num(0, 20000, 1, "W"),
        _req(CONF_MIN_SOC, c): _num(0, 50, 1, "%"),
        _req(CONF_MAX_SOC, c): _num(50, 100, 1, "%"),
        _opt(CONF_CHARGE_COUNTER, c): _ent("sensor", "energy"),
        _opt(CONF_DISCHARGE_COUNTER, c): _ent("sensor", "energy"),
    })


def grid_schema(c: dict[str, Any]) -> vol.Schema:
    return vol.Schema({
        _opt(CONF_IMPORT_POWER, c): _ent("sensor", "power"),
        _opt(CONF_EXPORT_POWER, c): _ent("sensor", "power"),
        _opt(CONF_IMPORT_COUNTERS, c): _ent("sensor", "energy", multiple=True),
        _opt(CONF_EXPORT_COUNTERS, c): _ent("sensor", "energy", multiple=True),
    })


def solar_schema(c: dict[str, Any]) -> vol.Schema:
    return vol.Schema({
        _opt(CONF_SOLAR_TODAY_REMAINING, c): _ent("sensor", "energy"),
        _opt(CONF_SOLAR_TOMORROW, c): _ent("sensor", "energy"),
        _opt(CONF_SOLAR_PEAK_TODAY, c): _ent("sensor", "timestamp"),
        _opt(CONF_SOLAR_PEAK_TOMORROW, c): _ent("sensor", "timestamp"),
        _req(CONF_PV_P90_FRACTION, c): _num(0, 1, 0.05),
    })


def economics_schema(c: dict[str, Any]) -> vol.Schema:
    return vol.Schema({
        _req(CONF_ETA_RT, c): _num(0.5, 1.0, 0.005),
        _req(CONF_WEAR_CT, c): _num(0, 30, 0.1, "ct/kWh"),
        _opt(CONF_PURCHASE_PRICE, c): _num(0, 20000, 1, "EUR"),
        _opt(CONF_WARRANTY_CYCLES, c): _num(0, 20000, 1),
        _req(CONF_DOD, c): _num(0.5, 1.0, 0.01),
        _req(CONF_MIN_MARGIN_CT, c): _num(0, 30, 0.1, "ct/kWh"),
        _req(CONF_FALLBACK_LOAD_W, c): _num(0, 10000, 10, "W"),
        _req(CONF_SAFE_MODE, c): _select(["IDLE", "SELF_CONSUME"], CONF_SAFE_MODE),
    })


class PowerplannerConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            src = user_input[CONF_PRICE_SOURCE]
            if src == PRICE_SOURCE_TIBBER and not self.hass.services.has_service("tibber", "get_prices"):
                errors["base"] = "tibber_missing"
            elif src == PRICE_SOURCE_ATTRIBUTES and not user_input.get(CONF_PRICE_ENTITY):
                errors[CONF_PRICE_ENTITY] = "required_for_source"
            else:
                self._data.update(user_input)
                return await self.async_step_battery()
        return self.async_show_form(step_id="user", data_schema=prices_schema(user_input or self._data),
                                    errors=errors)

    async def async_step_battery(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_MIN_SOC] >= user_input[CONF_MAX_SOC]:
                errors["base"] = "soc_range"
            else:
                self._data.update(user_input)
                return await self.async_step_grid()
        return self.async_show_form(step_id="battery", data_schema=battery_schema(user_input or self._data),
                                    errors=errors)

    async def async_step_grid(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            return await self.async_step_solar()
        return self.async_show_form(step_id="grid", data_schema=grid_schema(self._data))

    async def async_step_solar(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            return await self.async_step_economics()
        return self.async_show_form(step_id="solar", data_schema=solar_schema(self._data))

    async def async_step_economics(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            return self.async_create_entry(title="Powerplanner", data=self._data)
        return self.async_show_form(step_id="economics", data_schema=economics_schema(self._data))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return PowerplannerOptionsFlow()


class PowerplannerOptionsFlow(OptionsFlow):
    """Edit solar and economics; entity wiring changes go through reconfigure (later)."""

    def __init__(self) -> None:
        self._opts: dict[str, Any] = {}

    def _current(self) -> dict[str, Any]:
        return {**DEFAULTS, **self.config_entry.data, **self.config_entry.options, **self._opts}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._opts.update(user_input)
            for key in SOLAR_OPTIONAL:  # a cleared optional field must override entry.data
                self._opts.setdefault(key, None)
            return await self.async_step_economics()
        return self.async_show_form(step_id="init", data_schema=solar_schema(self._current()))

    async def async_step_economics(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._opts.update(user_input)
            for key in (CONF_PURCHASE_PRICE, CONF_WARRANTY_CYCLES):
                self._opts.setdefault(key, None)
            return self.async_create_entry(data=self._opts)
        return self.async_show_form(step_id="economics", data_schema=economics_schema(self._current()))
