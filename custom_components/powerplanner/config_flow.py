"""Config flow v2: detect known connectors first, ask manual questions only where needed.

Step 1 (user) is a menu: plan and control a battery ("setup"), or size one before buying
("sizing", no battery needed; core/sizing.py). "setup" shows what was found (Tibber, Marstek units, DSMR meter, Forecast.Solar) and
the tariff regime. Manual steps appear only for signals set to "manual". The last step holds
the economic knobs; every knob has a documented default.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.selector import (BooleanSelector, EntitySelector, EntitySelectorConfig,
                                            NumberSelector, NumberSelectorConfig, NumberSelectorMode,
                                            SelectOptionDict, SelectSelector, SelectSelectorConfig,
                                            SelectSelectorMode, TextSelector)

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import list_statistic_ids

from .connectors.presets import dsmr_meter, forecast_solar, marstek_battery, marstek_units
from .const import (
    CONF_BATTERIES, CONF_BATTERY_PRESET, CONF_CAPACITY_KWH, CONF_CHARGE_COUNTER,
    CONF_DISCHARGE_COUNTER, CONF_DOD, CONF_ENERGY_TAX_CT, CONF_ENERGY_TAX_2027_CT, CONF_ETA_RT, CONF_EXPORT_COUNTERS,
    CONF_EXPORT_FEE_CT, CONF_EXPORT_POWER, CONF_EXPORT_VAT, CONF_FALLBACK_LOAD_W,
    CONF_IMPORT_COUNTERS, CONF_IMPORT_POWER, CONF_MAX_CHARGE_ENTITY, CONF_MAX_CHARGE_W,
    CONF_MAX_DISCHARGE_ENTITY, CONF_MAX_DISCHARGE_W, CONF_MAX_SOC, CONF_METER_PRESET,
    CONF_MIN_MARGIN_CT, CONF_WINDOW_TOL_CT, CONF_MIN_SOC, CONF_POWER_ENTITY, CONF_POWER_INVERT, CONF_PRICE_ATTR_TODAY,
    CONF_PRICE_ATTR_TOMORROW, CONF_PRICE_ENTITY, CONF_PRICE_SOURCE, CONF_PRICES_ARE,
    CONF_PURCHASE_FEE_CT, CONF_PURCHASE_PRICE, CONF_PV_P90_FRACTION, CONF_SAFE_MODE,
    CONF_SOC_ENTITY, CONF_SOLAR_PEAK_TODAY, CONF_SOLAR_PEAK_TOMORROW, CONF_SOLAR_PRESET,
    CONF_SOLAR_TODAY_REMAINING, CONF_SOLAR_TOMORROW, CONF_TARIFF_MODE,
    CONF_VAT_PCT, CONF_WARRANTY_CYCLES, CONF_WEAR_CT, DEFAULTS, DOMAIN, PRICE_SOURCE_ATTRIBUTES,
    PRICE_SOURCE_TIBBER, TARIFF_MODES,
    CONF_ENTRY_MODE, CONF_MAX_UNITS, CONF_PRICE_STAT_ENTITY, CONF_SIZING_SOURCE, CONF_TIBBER_STAT_HOME,
    CONF_UNIT_CHARGE_W, CONF_UNIT_CYCLES, CONF_UNIT_DISCHARGE_W, CONF_UNIT_DOD, CONF_UNIT_ETA,
    CONF_UNIT_KWH, CONF_UNIT_PRICE, CONF_UNIT_STANDBY_W, CONF_UNIT_YEARS, ENTRY_SIZING,
    SIZING_DEFAULTS, SIZING_SOURCE_METER, SIZING_SOURCE_TIBBER,
)

TIBBER_CONSUMPTION_PREFIX = "tibber:energy_consumption_"

MANUAL, NONE = "manual", "none"


def _num(lo: float, hi: float, step: float, unit: str | None = None) -> NumberSelector:
    cfg: dict[str, Any] = {"min": lo, "max": hi, "step": step, "mode": NumberSelectorMode.BOX}
    if unit:
        cfg["unit_of_measurement"] = unit
    return NumberSelector(NumberSelectorConfig(**cfg))


def _select(options: list[str] | list[SelectOptionDict], key: str | None, multiple: bool = False) -> SelectSelector:
    cfg: dict[str, Any] = {"options": options, "mode": SelectSelectorMode.DROPDOWN, "multiple": multiple}
    if key:
        cfg["translation_key"] = key
    return SelectSelector(SelectSelectorConfig(**cfg))


def _ent(domain: str | list[str], device_class: str | None = None, multiple: bool = False) -> EntitySelector:
    cfg: dict[str, Any] = {"domain": domain, "multiple": multiple}
    if device_class:
        cfg["device_class"] = device_class
    return EntitySelector(EntitySelectorConfig(**cfg))


def _opt(key: str, current: dict[str, Any]) -> vol.Optional:
    val = current.get(key)
    return vol.Optional(key, description={"suggested_value": val} if val not in (None, "", []) else None)


def _req(key: str, current: dict[str, Any]) -> vol.Required:
    return vol.Required(key, default=current.get(key, DEFAULTS.get(key)))


def sizing_battery_schema(c: dict[str, Any]) -> vol.Schema:
    """One battery unit as sold, the number of units to compare and the 2027 tariff knobs."""
    def req(key: str) -> vol.Required:
        return vol.Required(key, default=c.get(key, SIZING_DEFAULTS.get(key, DEFAULTS.get(key))))
    return vol.Schema({
        req(CONF_UNIT_PRICE): _num(0, 50000, 1, "EUR"),
        req(CONF_UNIT_KWH): _num(0.5, 100, 0.01, "kWh"),
        req(CONF_UNIT_CHARGE_W): _num(100, 20000, 10, "W"),
        req(CONF_UNIT_DISCHARGE_W): _num(100, 20000, 10, "W"),
        req(CONF_UNIT_CYCLES): _num(100, 20000, 10),
        req(CONF_UNIT_DOD): _num(50, 100, 1, "%"),
        req(CONF_UNIT_YEARS): _num(1, 40, 0.5, "years"),
        req(CONF_UNIT_ETA): _num(0.5, 1.0, 0.005),
        req(CONF_UNIT_STANDBY_W): _num(0, 100, 0.5, "W"),
        req(CONF_MAX_UNITS): _num(1, 6, 1),
        req(CONF_PURCHASE_FEE_CT): _num(0, 20, 0.01, "ct/kWh"),
        req(CONF_ENERGY_TAX_CT): _num(0, 30, 0.001, "ct/kWh"),
        req(CONF_ENERGY_TAX_2027_CT): _num(0, 30, 0.001, "ct/kWh"),
        req(CONF_VAT_PCT): _num(0, 30, 0.1, "%"),
        req(CONF_EXPORT_VAT): BooleanSelector(),
        req(CONF_EXPORT_FEE_CT): _num(0, 20, 0.01, "ct/kWh"),
    })


def economics_schema(c: dict[str, Any]) -> vol.Schema:
    return vol.Schema({
        _req(CONF_ETA_RT, c): _num(0.5, 1.0, 0.005),
        _req(CONF_WEAR_CT, c): _num(0, 30, 0.1, "ct/kWh"),
        _opt(CONF_PURCHASE_PRICE, c): _num(0, 20000, 1, "EUR"),
        _opt(CONF_WARRANTY_CYCLES, c): _num(0, 20000, 1),
        _req(CONF_DOD, c): _num(0.5, 1.0, 0.01),
        _req(CONF_MIN_MARGIN_CT, c): _num(0, 30, 0.1, "ct/kWh"),
        _req(CONF_WINDOW_TOL_CT, c): _num(0, 10, 0.1, "ct/kWh"),
        _req(CONF_MIN_SOC, c): _num(0, 50, 1, "%"),
        _req(CONF_MAX_SOC, c): _num(50, 100, 1, "%"),
        _req(CONF_TARIFF_MODE, c): _select(TARIFF_MODES, CONF_TARIFF_MODE),
        _req(CONF_PURCHASE_FEE_CT, c): _num(0, 20, 0.01, "ct/kWh"),
        _req(CONF_ENERGY_TAX_CT, c): _num(0, 30, 0.001, "ct/kWh"),
        _req(CONF_ENERGY_TAX_2027_CT, c): _num(0, 30, 0.001, "ct/kWh"),
        _req(CONF_VAT_PCT, c): _num(0, 30, 0.1, "%"),
        _req(CONF_EXPORT_VAT, c): BooleanSelector(),
        _req(CONF_EXPORT_FEE_CT, c): _num(0, 20, 0.01, "ct/kWh"),
        _req(CONF_PV_P90_FRACTION, c): _num(0, 1, 0.05),
        _req(CONF_FALLBACK_LOAD_W, c): _num(0, 10000, 10, "W"),
        _req(CONF_SAFE_MODE, c): _select(["IDLE", "SELF_CONSUME"], CONF_SAFE_MODE),
    })


class PowerplannerConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 3

    def __init__(self) -> None:
        self._data: dict[str, Any] = {CONF_BATTERIES: []}
        self._pending: list[str] = []
        self._found: dict[str, Any] = {}

    # ------------------------------------------------------------------ detection
    def _detect(self) -> None:
        ids = self.hass.states.async_entity_ids()
        self._found = {
            "tibber": self.hass.services.has_service("tibber", "get_prices"),
            "marstek": marstek_units(ids),
            "dsmr": dsmr_meter(ids),
            "forecast_solar": forecast_solar(ids),
        }

    def _summary(self) -> str:
        f = self._found
        return "\n".join([
            f"- Prices: {'Tibber (tibber.get_prices)' if f['tibber'] else 'no Tibber found'}",
            f"- Battery: {', '.join('Marstek ' + u for u in f['marstek']) or 'no known battery found'}",
            f"- Meter: {f['dsmr']['import_power'] if f['dsmr'] else 'no DSMR meter found'}",
            f"- Solar: {f['forecast_solar']['today_remaining'] if f['forecast_solar'] else 'no Forecast.Solar found'}",
        ])

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["setup", "sizing"])

    # ------------------------------------------------------------------ sizing (no battery yet)
    async def _tibber_homes(self) -> list[str]:
        try:
            stats = await get_instance(self.hass).async_add_executor_job(list_statistic_ids, self.hass)
        except Exception:  # noqa: BLE001 - recorder not ready: offer the meter source only
            return []
        return sorted(s["statistic_id"][len(TIBBER_CONSUMPTION_PREFIX):] for s in stats
                      if s["statistic_id"].startswith(TIBBER_CONSUMPTION_PREFIX))

    async def async_step_sizing(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(ENTRY_SIZING)
        self._abort_if_unique_id_configured()
        homes = await self._tibber_homes()
        errors: dict[str, str] = {}
        if user_input is not None:
            src = user_input[CONF_SIZING_SOURCE]
            if src == SIZING_SOURCE_TIBBER and not homes:
                errors["base"] = "tibber_statistics_missing"
            elif src == SIZING_SOURCE_METER and not (user_input.get(CONF_IMPORT_COUNTERS)
                                                     and user_input.get(CONF_PRICE_STAT_ENTITY)):
                errors["base"] = "meter_statistics_incomplete"
            else:
                self._data = {CONF_ENTRY_MODE: ENTRY_SIZING, **user_input}
                if src == SIZING_SOURCE_TIBBER and not user_input.get(CONF_TIBBER_STAT_HOME):
                    self._data[CONF_TIBBER_STAT_HOME] = homes[0]
                return await self.async_step_sizing_battery()
        dsmr = dsmr_meter(self.hass.states.async_entity_ids()) or {}
        sources = ([SIZING_SOURCE_TIBBER] if homes else []) + [SIZING_SOURCE_METER]
        schema: dict[Any, Any] = {
            vol.Required(CONF_SIZING_SOURCE, default=sources[0]): _select(sources, CONF_SIZING_SOURCE)}
        if len(homes) > 1:
            schema[vol.Optional(CONF_TIBBER_STAT_HOME, default=homes[0])] = _select(homes, None)
        schema[vol.Optional(CONF_IMPORT_COUNTERS, description={"suggested_value": dsmr.get("import_counters")})] = \
            _ent("sensor", "energy", multiple=True)
        schema[vol.Optional(CONF_EXPORT_COUNTERS, description={"suggested_value": dsmr.get("export_counters")})] = \
            _ent("sensor", "energy", multiple=True)
        schema[vol.Optional(CONF_PRICE_STAT_ENTITY)] = _ent("sensor")
        return self.async_show_form(step_id="sizing", data_schema=vol.Schema(schema), errors=errors,
                                    description_placeholders={"homes": str(len(homes))})

    async def async_step_sizing_battery(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            return self.async_create_entry(title="Powerplanner battery sizing", data=self._data)
        c = {**DEFAULTS, **SIZING_DEFAULTS, **self._data}
        return self.async_show_form(step_id="sizing_battery", data_schema=sizing_battery_schema(c))

    # ------------------------------------------------------------------ plan and control
    async def async_step_setup(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        # One planner per HA (it drives the battery); a sizing entry may exist next to it.
        if any(e.data.get(CONF_ENTRY_MODE) != ENTRY_SIZING for e in self._async_current_entries()):
            return self.async_abort(reason="single_instance_allowed")
        if not self._found:
            self._detect()
        f = self._found
        errors: dict[str, str] = {}
        if user_input is not None:
            batt = user_input[CONF_BATTERY_PRESET]
            if not batt:
                errors[CONF_BATTERY_PRESET] = "battery_required"
            elif MANUAL in batt and len(batt) > 1:
                errors[CONF_BATTERY_PRESET] = "manual_exclusive"
            elif user_input[CONF_PRICE_SOURCE] == PRICE_SOURCE_TIBBER and not f["tibber"]:
                errors["base"] = "tibber_missing"
            else:
                return await self._apply_presets(user_input)

        price_opts = ([PRICE_SOURCE_TIBBER] if f["tibber"] else []) + [PRICE_SOURCE_ATTRIBUTES]
        batt_opts = [SelectOptionDict(value=u, label=f"Marstek {u} (Modbus TCP package)") for u in f["marstek"]]
        batt_opts.append(SelectOptionDict(value=MANUAL, label="Manual entity selection"))
        meter_opts = (["dsmr"] if f["dsmr"] else []) + [MANUAL, NONE]
        solar_opts = (["forecast_solar"] if f["forecast_solar"] else []) + [MANUAL, NONE]
        schema = vol.Schema({
            vol.Required(CONF_PRICE_SOURCE, default=price_opts[0]): _select(price_opts, CONF_PRICE_SOURCE),
            vol.Required(CONF_BATTERY_PRESET, default=f["marstek"] or [MANUAL]): _select(batt_opts, None, multiple=True),
            vol.Required(CONF_METER_PRESET, default=meter_opts[0]): _select(meter_opts, CONF_METER_PRESET),
            vol.Required(CONF_SOLAR_PRESET, default=solar_opts[0]): _select(solar_opts, CONF_SOLAR_PRESET),
            vol.Required(CONF_TARIFF_MODE, default=DEFAULTS[CONF_TARIFF_MODE]): _select(TARIFF_MODES, CONF_TARIFF_MODE),
        })
        return self.async_show_form(step_id="setup", data_schema=schema, errors=errors,
                                    description_placeholders={"found": self._summary()})

    async def _apply_presets(self, ui: dict[str, Any]) -> ConfigFlowResult:
        f, d = self._found, self._data
        d[CONF_PRICE_SOURCE] = ui[CONF_PRICE_SOURCE]
        d[CONF_TARIFF_MODE] = ui[CONF_TARIFF_MODE]
        d[CONF_PRICES_ARE] = "all_in"  # Tibber prices are all-in; asked only for sensor attributes
        if ui[CONF_PRICE_SOURCE] == PRICE_SOURCE_ATTRIBUTES:
            self._pending.append("prices")
        if MANUAL in ui[CONF_BATTERY_PRESET]:
            self._pending.append("battery")
        else:
            d[CONF_BATTERIES] = [marstek_battery(u) for u in ui[CONF_BATTERY_PRESET]]
        meter = ui[CONF_METER_PRESET]
        if meter == "dsmr" and f["dsmr"]:
            m = f["dsmr"]
            d.update({CONF_IMPORT_POWER: m["import_power"], CONF_EXPORT_POWER: m["export_power"],
                      CONF_IMPORT_COUNTERS: m["import_counters"], CONF_EXPORT_COUNTERS: m["export_counters"]})
        elif meter == MANUAL:
            self._pending.append("grid")
        solar = ui[CONF_SOLAR_PRESET]
        if solar == "forecast_solar" and f["forecast_solar"]:
            s = f["forecast_solar"]
            d.update({CONF_SOLAR_TODAY_REMAINING: s.get("today_remaining"), CONF_SOLAR_TOMORROW: s.get("tomorrow"),
                      CONF_SOLAR_PEAK_TODAY: s.get("peak_today"), CONF_SOLAR_PEAK_TOMORROW: s.get("peak_tomorrow")})
        elif solar == MANUAL:
            self._pending.append("solar")
        self._pending.append("economics")
        return await self._next()

    async def _next(self) -> ConfigFlowResult:
        step = self._pending.pop(0)
        return await getattr(self, f"async_step_{step}")()

    # ------------------------------------------------------------------ manual steps
    async def async_step_prices(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            return await self._next()
        c = {**DEFAULTS, **self._data}
        return self.async_show_form(step_id="prices", data_schema=vol.Schema({
            vol.Required(CONF_PRICE_ENTITY): _ent("sensor"),
            _req(CONF_PRICE_ATTR_TODAY, c): TextSelector(),
            _req(CONF_PRICE_ATTR_TOMORROW, c): TextSelector(),
            _req(CONF_PRICES_ARE, c): _select(["all_in", "market"], CONF_PRICES_ARE),
        }))

    async def async_step_battery(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            u = user_input
            self._data[CONF_BATTERIES] = [{
                "name": "Battery", "soc": u[CONF_SOC_ENTITY], "power": u[CONF_POWER_ENTITY],
                "invert": u.get(CONF_POWER_INVERT, False), "capacity_kwh": u[CONF_CAPACITY_KWH],
                "max_charge_entity": u.get(CONF_MAX_CHARGE_ENTITY),
                "max_discharge_entity": u.get(CONF_MAX_DISCHARGE_ENTITY),
                "max_charge_w": u[CONF_MAX_CHARGE_W], "max_discharge_w": u[CONF_MAX_DISCHARGE_W],
                "charge_counter": u.get(CONF_CHARGE_COUNTER), "discharge_counter": u.get(CONF_DISCHARGE_COUNTER),
            }]
            return await self._next()
        c = DEFAULTS
        return self.async_show_form(step_id="battery", data_schema=vol.Schema({
            vol.Required(CONF_SOC_ENTITY): _ent("sensor", "battery"),
            vol.Required(CONF_POWER_ENTITY): _ent("sensor", "power"),
            _req(CONF_POWER_INVERT, c): BooleanSelector(),
            _req(CONF_CAPACITY_KWH, c): _num(0.5, 100, 0.01, "kWh"),
            vol.Optional(CONF_MAX_CHARGE_ENTITY): _ent(["number", "sensor"]),
            vol.Optional(CONF_MAX_DISCHARGE_ENTITY): _ent(["number", "sensor"]),
            _req(CONF_MAX_CHARGE_W, c): _num(0, 20000, 1, "W"),
            _req(CONF_MAX_DISCHARGE_W, c): _num(0, 20000, 1, "W"),
            vol.Optional(CONF_CHARGE_COUNTER): _ent("sensor", "energy"),
            vol.Optional(CONF_DISCHARGE_COUNTER): _ent("sensor", "energy"),
        }))

    async def async_step_grid(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            return await self._next()
        return self.async_show_form(step_id="grid", data_schema=vol.Schema({
            vol.Optional(CONF_IMPORT_POWER): _ent("sensor", "power"),
            vol.Optional(CONF_EXPORT_POWER): _ent("sensor", "power"),
            vol.Optional(CONF_IMPORT_COUNTERS): _ent("sensor", "energy", multiple=True),
            vol.Optional(CONF_EXPORT_COUNTERS): _ent("sensor", "energy", multiple=True),
        }))

    async def async_step_solar(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            self._data.update(user_input)
            return await self._next()
        return self.async_show_form(step_id="solar", data_schema=vol.Schema({
            vol.Optional(CONF_SOLAR_TODAY_REMAINING): _ent("sensor", "energy"),
            vol.Optional(CONF_SOLAR_TOMORROW): _ent("sensor", "energy"),
            vol.Optional(CONF_SOLAR_PEAK_TODAY): _ent("sensor", "timestamp"),
            vol.Optional(CONF_SOLAR_PEAK_TOMORROW): _ent("sensor", "timestamp"),
        }))

    async def async_step_economics(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_MIN_SOC] >= user_input[CONF_MAX_SOC]:
                errors["base"] = "soc_range"
            else:
                self._data.update(user_input)
                return self.async_create_entry(title="Powerplanner", data=self._data)
        c = {**DEFAULTS, **self._data}
        return self.async_show_form(step_id="economics", data_schema=economics_schema(c), errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return PowerplannerOptionsFlow()


class PowerplannerOptionsFlow(OptionsFlow):
    """Edit economics and tariff. Entity wiring: remove and re-add (reconfigure later)."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self.config_entry.data.get(CONF_ENTRY_MODE) == ENTRY_SIZING:
            if user_input is not None:
                return self.async_create_entry(data={**self.config_entry.options, **user_input})
            c = {**DEFAULTS, **SIZING_DEFAULTS, **self.config_entry.data, **self.config_entry.options}
            return self.async_show_form(step_id="init", data_schema=sizing_battery_schema(c))
        if user_input is not None:
            opts = {**self.config_entry.options, **user_input}  # keep operating mode / response
            for key in (CONF_PURCHASE_PRICE, CONF_WARRANTY_CYCLES):  # cleared field overrides data
                opts.setdefault(key, None)
            return self.async_create_entry(data=opts)
        c = {**DEFAULTS, **self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(step_id="init", data_schema=economics_schema(c))
