"""HA-level tests: config flow, setup in shadow mode, safe mode, unavailable blips (tests 12, 23)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.powerplanner.const import (
    CONF_CAPACITY_KWH, CONF_CHARGE_COUNTER, CONF_DISCHARGE_COUNTER, CONF_IMPORT_COUNTERS,
    CONF_MAX_CHARGE_ENTITY, CONF_MAX_DISCHARGE_ENTITY, CONF_POWER_ENTITY, CONF_SOC_ENTITY,
    CONF_SOLAR_TODAY_REMAINING, CONF_SOLAR_TOMORROW, DEFAULTS, DOMAIN,
)

SOC = "sensor.test_battery_soc"
POWER = "sensor.test_battery_ac_power"
MAX_C = "number.test_battery_max_charge_power"
MAX_D = "number.test_battery_max_discharge_power"
CHG = "sensor.test_battery_charged"
DIS = "sensor.test_battery_discharged"
IMP = "sensor.test_meter_import"
PV_TODAY = "sensor.test_pv_remaining"
PV_TOMORROW = "sensor.test_pv_tomorrow"

# Evening peak with a cheap night: enough spread to act at default wear/margin.
def _price(local: datetime) -> float:
    h = local.hour
    if 1 <= h < 5:
        return 0.20
    if 17 <= h < 21:
        return 0.45
    return 0.30


def _register_tibber(hass: HomeAssistant, tomorrow: bool = True, fail: bool = False) -> list[dict]:
    calls: list[dict] = []

    async def handler(call: ServiceCall) -> dict[str, Any]:
        calls.append(dict(call.data))
        if fail:
            raise ValueError("tibber down")
        tz = dt_util.get_default_time_zone()
        start = datetime.strptime(call.data["start"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=tz)
        if not tomorrow and start.date() > dt_util.now().date():
            return {"prices": {"null": []}}
        out, t = [], start
        while t.date() == start.date():
            out.append({"start_time": t.isoformat(), "price": _price(t)})
            t = (t.astimezone(dt_util.UTC) + timedelta(minutes=15)).astimezone(tz)
        return {"prices": {"null": out}}

    hass.services.async_register("tibber", "get_prices", handler, supports_response=SupportsResponse.ONLY)
    return calls


def _set_states(hass: HomeAssistant, soc: str = "60") -> None:
    hass.states.async_set(SOC, soc, {"unit_of_measurement": "%", "device_class": "battery"})
    hass.states.async_set(POWER, "0", {"unit_of_measurement": "W", "device_class": "power"})
    hass.states.async_set(MAX_C, "1500", {"unit_of_measurement": "W"})
    hass.states.async_set(MAX_D, "1.0", {"unit_of_measurement": "kW"})  # unit conversion
    hass.states.async_set(CHG, "194.0", {"unit_of_measurement": "kWh", "device_class": "energy"})
    hass.states.async_set(DIS, "165.0", {"unit_of_measurement": "kWh", "device_class": "energy"})
    hass.states.async_set(PV_TODAY, "0.5", {"unit_of_measurement": "kWh", "device_class": "energy"})
    hass.states.async_set(PV_TOMORROW, "1700", {"unit_of_measurement": "Wh", "device_class": "energy"})


def _entry_data() -> dict[str, Any]:
    return {**DEFAULTS, CONF_SOC_ENTITY: SOC, CONF_POWER_ENTITY: POWER, CONF_CAPACITY_KWH: 5.12,
            CONF_MAX_CHARGE_ENTITY: MAX_C, CONF_MAX_DISCHARGE_ENTITY: MAX_D, CONF_CHARGE_COUNTER: CHG,
            CONF_DISCHARGE_COUNTER: DIS, CONF_IMPORT_COUNTERS: [IMP],
            CONF_SOLAR_TODAY_REMAINING: PV_TODAY, CONF_SOLAR_TOMORROW: PV_TOMORROW}


@pytest.fixture
async def amsterdam(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    hass.config.latitude, hass.config.longitude = 52.1, 5.3  # generic NL location


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=_entry_data(), title="Powerplanner")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_config_flow_creates_entry(recorder_mock, hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "user"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {
        "price_source": "tibber_action", "price_attr_today": "raw_today", "price_attr_tomorrow": "raw_tomorrow",
        "prices_are": "all_in", "export_mode": "tariff"})
    assert r["step_id"] == "battery"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {
        CONF_SOC_ENTITY: SOC, CONF_POWER_ENTITY: POWER, "battery_power_invert": False,
        CONF_CAPACITY_KWH: 5.12, "max_charge_w": 1500, "max_discharge_w": 1000,
        "min_soc_pct": 12, "max_soc_pct": 100})
    assert r["step_id"] == "grid"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["step_id"] == "solar"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"pv_p90_fraction": 0.3})
    assert r["step_id"] == "economics"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {
        "eta_rt": 0.85, "wear_ct": 4.0, "depth_of_discharge": 0.9, "min_margin_ct": 3.0,
        "fallback_load_w": 500, "safe_mode": "IDLE"})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["data"][CONF_SOC_ENTITY] == SOC


async def test_config_flow_without_tibber_shows_error(recorder_mock, hass: HomeAssistant) -> None:
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {
        "price_source": "tibber_action", "price_attr_today": "raw_today", "price_attr_tomorrow": "raw_tomorrow",
        "prices_are": "all_in", "export_mode": "tariff"})
    assert r["type"] is FlowResultType.FORM and r["errors"] == {"base": "tibber_missing"}


async def test_setup_plans_in_shadow_mode(recorder_mock, hass: HomeAssistant, amsterdam) -> None:
    calls = _register_tibber(hass)
    _set_states(hass)
    await _setup(hass)
    assert len(calls) == 2  # today and tomorrow, by start date
    mode = hass.states.get("sensor.powerplanner_mode")
    assert mode is not None and mode.state in ("IDLE", "SELF_CONSUME", "ABSORB_PV", "CHARGE_GRID", "DISCHARGE")
    assert mode.attributes["operating_mode"] == "shadow"
    assert hass.states.get("sensor.powerplanner_reason").state != "DATA_STALE_SAFE_MODE"
    plan = hass.states.get("sensor.powerplanner_plan")
    assert int(plan.state) > 96 and plan.attributes["quarters"][0]["mode"]
    assert plan.attributes["battery"]["max_discharge_w"] == 1000.0  # kW entity converted
    assert float(hass.states.get("sensor.powerplanner_stored_value").state) > 0
    # PV: 0.5 kWh today (maybe after sunset in test time) + 1.7 kWh tomorrow (Wh converted)
    pv = hass.states.get("sensor.powerplanner_pv_forecast_horizon")
    assert pv.attributes["tomorrow_kwh"] == pytest.approx(1.7)


async def test_stale_prices_enter_safe_mode_without_crash(recorder_mock, hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass, fail=True)
    _set_states(hass)
    await _setup(hass)
    assert hass.states.get("sensor.powerplanner_reason").state == "DATA_STALE_SAFE_MODE"
    assert hass.states.get("sensor.powerplanner_mode").state == "IDLE"
    assert "price fetch failed" in str(hass.states.get("sensor.powerplanner_mode").attributes["warnings"])


async def test_unavailable_blip_keeps_planning(recorder_mock, hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass)
    _set_states(hass)
    entry = await _setup(hass)
    hass.states.async_set(SOC, "unavailable")
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.powerplanner_reason").state != "DATA_STALE_SAFE_MODE"


async def test_partial_horizon_before_publication(recorder_mock, hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass, tomorrow=False)
    _set_states(hass)
    await _setup(hass)
    end = dt_util.parse_datetime(hass.states.get("sensor.powerplanner_horizon_end").state)
    assert end <= dt_util.start_of_local_day() + timedelta(days=1, hours=1)


async def test_unload(recorder_mock, hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass)
    _set_states(hass)
    entry = await _setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
