"""HA-level tests: detection-first config flow, setup in shadow mode, safe mode, blips, migration."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.powerplanner.connectors.presets import marstek_battery
from custom_components.powerplanner.const import CONF_BATTERIES, DEFAULTS, DOMAIN

DSMR = "sensor.electricity_meter"


def _price(local: datetime) -> float:
    """Evening peak with a cheap night (all-in EUR/kWh)."""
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


def _marstek_states(hass: HomeAssistant, unit: str, soc: str = "60") -> None:
    b = marstek_battery(unit)
    hass.states.async_set(b["soc"], soc, {"unit_of_measurement": "%", "device_class": "battery"})
    hass.states.async_set(b["power"], "0", {"unit_of_measurement": "W", "device_class": "power"})
    hass.states.async_set(b["capacity_entity"], "5.12", {"unit_of_measurement": "kWh"})
    hass.states.async_set(b["max_charge_entity"], "1500", {"unit_of_measurement": "W"})
    hass.states.async_set(b["max_discharge_entity"], "1.0", {"unit_of_measurement": "kW"})  # unit conversion
    hass.states.async_set(b["charge_counter"], "194.0", {"unit_of_measurement": "kWh", "device_class": "energy"})
    hass.states.async_set(b["discharge_counter"], "165.0", {"unit_of_measurement": "kWh", "device_class": "energy"})


def _other_states(hass: HomeAssistant) -> None:
    hass.states.async_set(f"{DSMR}_power_consumption", "1.2", {"unit_of_measurement": "kW"})
    hass.states.async_set(f"{DSMR}_power_production", "0.0", {"unit_of_measurement": "kW"})
    for d in ("consumption", "production"):
        for i in (1, 2):
            hass.states.async_set(f"{DSMR}_energy_{d}_tarif_{i}", "1000", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.energy_production_today_remaining", "0.5", {"unit_of_measurement": "kWh"})
    hass.states.async_set("sensor.energy_production_tomorrow", "1700", {"unit_of_measurement": "Wh"})


@pytest.fixture
async def amsterdam(hass: HomeAssistant) -> None:
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    hass.config.latitude, hass.config.longitude = 52.1, 5.3  # generic NL location


async def _setup(hass: HomeAssistant, **overrides: Any) -> MockConfigEntry:
    data = {**DEFAULTS, CONF_BATTERIES: [marstek_battery("m1")],
            "grid_import_counters": [f"{DSMR}_energy_consumption_tarif_1"],
            "solar_today_remaining_entity": "sensor.energy_production_today_remaining",
            "solar_tomorrow_entity": "sensor.energy_production_tomorrow", **overrides}
    entry = MockConfigEntry(domain=DOMAIN, data=data, title="Powerplanner", version=3)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _start_setup(hass: HomeAssistant) -> dict:
    """The first step is a menu: plan and control a battery, or size one."""
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert r["type"] is FlowResultType.MENU and r["menu_options"] == ["setup", "sizing"]
    return await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "setup"})


async def test_flow_detects_presets_two_screens(hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass)
    _marstek_states(hass, "m1")
    _marstek_states(hass, "m2")
    _other_states(hass)
    r = await _start_setup(hass)
    assert r["step_id"] == "setup"
    assert "Marstek m1, Marstek m2" in r["description_placeholders"]["found"]
    defaults = {k.schema: k.default() for k in r["data_schema"].schema if callable(getattr(k, "default", None))}
    assert defaults["price_source"] == "tibber_action" and defaults["battery_preset"] == ["m1", "m2"]
    assert defaults["meter_preset"] == "dsmr" and defaults["solar_preset"] == "forecast_solar"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], defaults)
    assert r["step_id"] == "economics"  # nothing manual: straight to economics
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    d = r["data"]
    assert [b["soc"] for b in d[CONF_BATTERIES]] == ["sensor.marstek_m1_battery_state_of_charge",
                                                     "sensor.marstek_m2_battery_state_of_charge"]
    assert d["grid_export_counters"] == [f"{DSMR}_energy_production_tarif_1", f"{DSMR}_energy_production_tarif_2"]
    assert d["solar_tomorrow_entity"] == "sensor.energy_production_tomorrow"
    assert d["prices_are"] == "all_in" and d["tariff_mode"] == "nl_auto"


async def test_flow_manual_battery_and_no_tibber(hass: HomeAssistant) -> None:
    r = await _start_setup(hass)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {
        "price_source": "sensor_attributes", "battery_preset": ["manual"], "meter_preset": "none",
        "solar_preset": "none", "tariff_mode": "nl_no_netting"})
    assert r["step_id"] == "prices"
    hass.states.async_set("sensor.np", "0.1")
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"price_entity": "sensor.np"})
    assert r["step_id"] == "battery"
    hass.states.async_set("sensor.b_soc", "50", {"device_class": "battery"})
    hass.states.async_set("sensor.b_p", "0", {"device_class": "power"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"soc_entity": "sensor.b_soc",
                                                                      "battery_power_entity": "sensor.b_p"})
    assert r["step_id"] == "economics"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["data"][CONF_BATTERIES][0]["capacity_kwh"] == 5.12


async def test_flow_rejects_manual_plus_detected(hass: HomeAssistant) -> None:
    _marstek_states(hass, "m1")
    r = await _start_setup(hass)
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {
        "price_source": "sensor_attributes", "battery_preset": ["m1", "manual"], "meter_preset": "none",
        "solar_preset": "none", "tariff_mode": "nl_auto"})
    assert r["errors"] == {"battery_preset": "manual_exclusive"}


async def test_setup_plans_in_shadow_mode(hass: HomeAssistant, amsterdam) -> None:
    calls = _register_tibber(hass)
    _marstek_states(hass, "m1")
    _other_states(hass)
    entry = await _setup(hass)
    assert len(calls) == 2  # today and tomorrow, by start date
    mode = hass.states.get("sensor.powerplanner_mode")
    assert mode is not None and mode.attributes["operating_mode"] == "shadow"
    assert hass.states.get("sensor.powerplanner_reason").state != "DATA_STALE_SAFE_MODE"
    plan = hass.states.get("sensor.powerplanner_plan")
    assert int(plan.state) > 96 and plan.attributes["quarters"][0]["mode"]
    assert plan.attributes["quarters"][0]["price_ct"] is not None
    assert plan.attributes["quarters"][0]["explanation"]  # per quarter, for the chart tooltip
    segs = plan.attributes["segments"]
    assert segs and sum(g["quarters"] for g in segs) == int(plan.state)
    assert plan.attributes["battery"]["max_discharge_w"] == 1000.0  # kW entity converted
    hist = hass.states.get("sensor.powerplanner_history")
    assert hist is not None and int(hist.state) == 1  # the running quarter
    q = hist.attributes["quarters"][0]
    assert q["start"] == plan.attributes["quarters"][0]["start"] and q["reason"] and q["price_ct"] is not None
    assert q["battery_w"] is None  # still open
    assert q["forecast_load_w"] is not None  # the planner's assumption is logged (forecast plan step 1)
    stored = entry.runtime_data._store_data()["pv_history"]  # PV forecast kept for the load estimate
    assert q["start"] in stored
    assert float(hass.states.get("sensor.powerplanner_stored_value").state) > 0
    pv = hass.states.get("sensor.powerplanner_pv_forecast_horizon")
    assert pv.attributes["tomorrow_kwh"] == pytest.approx(1.7)  # Wh converted
    # Savings: no closed quarter yet, so nothing is claimed; long-term statistics are set up.
    today = hass.states.get("sensor.powerplanner_savings_today")
    total = hass.states.get("sensor.powerplanner_savings_total")
    assert today is not None and today.state == "unknown"
    assert float(total.state) == 0 and total.attributes["state_class"] == "total"
    assert total.attributes["unit_of_measurement"] == "EUR" and total.attributes["days"] == []


async def test_two_marsteks_are_one_virtual_battery(hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass)
    _marstek_states(hass, "m1", soc="50")
    _marstek_states(hass, "m2", soc="100")
    await _setup(hass, **{CONF_BATTERIES: [marstek_battery("m1"), marstek_battery("m2")]})
    b = hass.states.get("sensor.powerplanner_plan").attributes["battery"]
    assert b["capacity_kwh"] == pytest.approx(10.24) and b["max_charge_w"] == 3000
    assert b["soc_pct"] == pytest.approx(75.0)


async def test_stale_prices_enter_safe_mode_without_crash(hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass, fail=True)
    _marstek_states(hass, "m1")
    await _setup(hass)
    assert hass.states.get("sensor.powerplanner_reason").state == "DATA_STALE_SAFE_MODE"
    assert hass.states.get("sensor.powerplanner_mode").state == "IDLE"
    assert "price fetch failed" in str(hass.states.get("sensor.powerplanner_mode").attributes["warnings"])


async def test_unavailable_blip_keeps_planning(hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass)
    _marstek_states(hass, "m1")
    entry = await _setup(hass)
    hass.states.async_set("sensor.marstek_m1_battery_state_of_charge", "unavailable")
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.powerplanner_reason").state != "DATA_STALE_SAFE_MODE"


async def test_partial_horizon_before_publication(hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass, tomorrow=False)
    _marstek_states(hass, "m1")
    await _setup(hass)
    end = dt_util.parse_datetime(hass.states.get("sensor.powerplanner_horizon_end").state)
    assert end <= dt_util.start_of_local_day() + timedelta(days=1, hours=1)


async def test_tibber_prices_are_not_taxed_twice(hass: HomeAssistant, amsterdam) -> None:
    """Regression: v1 allowed 'market' with Tibber, which added fee, tax and VAT again."""
    _register_tibber(hass)
    _marstek_states(hass, "m1")
    await _setup(hass, prices_are="market")  # ignored for Tibber
    q0 = hass.states.get("sensor.powerplanner_plan").attributes["quarters"][0]
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    price0 = entry.runtime_data._prices_at(dt_util.parse_datetime(q0["start"]))
    assert price0 in (0.20, 0.30, 0.45)


async def test_migration_v1_to_v2(hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass)
    _marstek_states(hass, "m1")
    v1 = {**{k: v for k, v in DEFAULTS.items() if k != "tariff_mode"}, "export_mode": "tariff",
          "prices_are": "market", "soc_entity": "sensor.marstek_m1_battery_state_of_charge",
          "battery_power_entity": "sensor.marstek_m1_ac_power", "capacity_kwh": 5.12}
    entry = MockConfigEntry(domain=DOMAIN, data=v1, title="Powerplanner", version=1)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.version == 3
    assert entry.data["batteries"][0]["control"]["forcible"] == "select.marstek_m1_forcible_charge_discharge"
    assert entry.data["batteries"][0]["max_charge_entity"] == "sensor.marstek_m1_max_charge_power_number"
    assert entry.data[CONF_BATTERIES][0]["capacity_entity"] == "sensor.marstek_m1_battery_total_energy"
    assert entry.data["tariff_mode"] == "nl_auto" and entry.data["prices_are"] == "all_in"
    assert "soc_entity" not in entry.data


async def test_unload(hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass)
    _marstek_states(hass, "m1")
    entry = await _setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_shadow_setpoint_follows_load(hass: HomeAssistant, amsterdam) -> None:
    """In a discharge window the shadow follower covers the load, capped, and never exports."""
    from custom_components.powerplanner.core.dispatch import Dispatch
    from custom_components.powerplanner.core.models import Mode

    _register_tibber(hass)
    _marstek_states(hass, "m1")
    _other_states(hass)
    entry = await _setup(hass, grid_import_power_entity=f"{DSMR}_power_consumption",
                         grid_export_power_entity=f"{DSMR}_power_production",
                         controller_response="aggressive")
    coord = entry.runtime_data
    assert hass.states.get("sensor.powerplanner_setpoint") is not None
    assert "windows" in hass.states.get("sensor.powerplanner_plan").attributes
    coord.data.dispatch = Dispatch(Mode.DISCHARGE, True, 1000, coord.data.soc_kwh - 1.0)
    coord.update_setpoint()
    await hass.async_block_till_done()
    sp = hass.states.get("sensor.powerplanner_setpoint")
    assert float(sp.state) == 1000  # 1200 W load, capped at 1000 W
    assert sp.attributes["reason"] == "follow_load" and sp.attributes["net_load_w"] == 1200
    # load drops: battery gives 1000 W, meter shows 700 W export -> net load 300 W
    hass.states.async_set(f"{DSMR}_power_consumption", "0.0", {"unit_of_measurement": "kW"})
    hass.states.async_set(f"{DSMR}_power_production", "0.7", {"unit_of_measurement": "kW"})
    b = marstek_battery("m1")
    hass.states.async_set(b["power"], "1000", {"unit_of_measurement": "W", "device_class": "power"})
    coord.update_setpoint()
    await hass.async_block_till_done()
    assert float(hass.states.get("sensor.powerplanner_setpoint").state) == 290  # aggressive: 10 W bias


def _control_states(hass: HomeAssistant, unit: str = "m1", rs485: str = "21947") -> None:
    c = marstek_battery(unit)["control"]
    for k in ("rs485", "forcible", "charge_power", "discharge_power"):
        hass.states.async_set(c[k], "unknown")
    hass.states.async_set(c["rb_rs485"], rs485)
    hass.states.async_set(c["rb_forcible"], "0")
    hass.states.async_set(c["rb_charge_power"], "0", {"unit_of_measurement": "W"})
    hass.states.async_set(c["rb_discharge_power"], "0", {"unit_of_measurement": "W"})


@pytest.fixture
def writes(monkeypatch) -> list:
    from custom_components.powerplanner.connectors.marstek_control import MarstekController
    calls: list = []

    async def sel(self, entity_id, option):
        calls.append((entity_id, option))

    async def num(self, entity_id, value):
        calls.append((entity_id, int(round(value))))
    monkeypatch.setattr(MarstekController, "_select", sel)
    monkeypatch.setattr(MarstekController, "_number", num)
    return calls


async def _active_setup(hass: HomeAssistant):
    _register_tibber(hass)
    _marstek_states(hass, "m1")
    _control_states(hass)
    _other_states(hass)
    return await _setup(hass, grid_import_power_entity=f"{DSMR}_power_consumption",
                        grid_export_power_entity=f"{DSMR}_power_production",
                        controller_response="aggressive")


async def test_active_mode_writes_discharge_to_marstek_and_stops_on_unload(hass, amsterdam, writes) -> None:
    from custom_components.powerplanner.core.dispatch import Dispatch
    from custom_components.powerplanner.core.models import Mode

    entry = await _active_setup(hass)
    coord = entry.runtime_data
    assert hass.states.get("sensor.powerplanner_control").state == "shadow"
    coord.data.dispatch = Dispatch(Mode.DISCHARGE, True, 1000, coord.data.soc_kwh - 1.0)
    coord.update_setpoint()
    await hass.async_block_till_done()
    assert writes == [], "shadow mode never writes"

    await hass.services.async_call("select", "select_option", {
        "entity_id": "select.powerplanner_operating_mode", "option": "active"}, blocking=True)
    await hass.async_block_till_done()
    assert entry.state.name == "LOADED" and coord.cfg["operating_mode"] == "active"  # live, no reload
    coord.data.dispatch = Dispatch(Mode.DISCHARGE, True, 1000, coord.data.soc_kwh - 1.0)
    coord.update_setpoint()
    await hass.async_block_till_done()
    c = marstek_battery("m1")["control"]
    assert (c["rs485"], "enable") in writes
    assert (c["discharge_power"], 1000) in writes  # 1200 W load, capped at 1000 W
    assert writes[-1] == (c["forcible"], "discharge")
    assert writes.count((c["rs485"], "enable")) == 1, "no RS485 re-send while the read-back lags"
    assert hass.states.get("sensor.powerplanner_control").state == "active"

    writes.clear()
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert (c["forcible"], "stop") in writes, "unload leaves the battery idle, never a running forcible"


async def test_rs485_off_while_idle_is_a_mismatch_and_re_enabled(hass, amsterdam, writes, freezer) -> None:
    """30 Dec 2026: writing the Marstek work mode disabled RS485 control while the battery idled
    (stop); control kept saying "following plan". RS485 is now checked in stop too."""
    from datetime import timedelta

    from custom_components.powerplanner.core.dispatch import Dispatch
    from custom_components.powerplanner.core.models import Mode

    entry = await _active_setup(hass)
    coord = entry.runtime_data
    c = marstek_battery("m1")["control"]
    await hass.services.async_call("select", "select_option", {
        "entity_id": "select.powerplanner_operating_mode", "option": "active"}, blocking=True)
    await hass.async_block_till_done()
    idle = Dispatch(Mode.IDLE, False, 0, coord.data.soc_kwh)

    async def tick(seconds: int) -> str:
        freezer.tick(timedelta(seconds=seconds))
        coord.data.dispatch = idle
        coord.update_setpoint()
        await hass.async_block_till_done()
        return hass.states.get("sensor.powerplanner_control").state

    await tick(1)
    assert (c["rs485"], "enable") in writes, "stop keeps RS485 control enabled"
    hass.states.async_set(c["rb_rs485"], "21930")
    assert await tick(60) == "active"

    writes.clear()
    hass.states.async_set(c["rb_rs485"], "21947")  # something else disabled it while idle
    assert await tick(60) == "mismatch"
    assert "RS485 control off" in hass.states.get("sensor.powerplanner_control").attributes["reason"]
    await hass.async_block_till_done()
    assert (c["rs485"], "enable") in writes and (c["forcible"], "stop") in writes
    n = len(writes)
    assert await tick(10) == "active", "read-back lag after the re-send is not a mismatch"
    assert len(writes) == n, "no re-send while the read-back lags"
    hass.states.async_set(c["rb_rs485"], "21930")
    assert await tick(60) == "active"


async def test_missing_meter_is_visible_and_notified(hass, amsterdam, writes, freezer, monkeypatch) -> None:
    """1-2 Dec 2026: the P1 meter was unavailable for 40 h, control idled the battery and still
    said "following plan". Now: control state no_data with the reason, a plan warning, a
    notification after 10 minutes, dismissed once the meter is back."""
    from datetime import timedelta

    from homeassistant.components import persistent_notification
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    from custom_components.powerplanner.core.dispatch import Dispatch
    from custom_components.powerplanner.core.models import Mode

    notes: list = []
    monkeypatch.setattr(persistent_notification, "async_create",
                        lambda hass, msg, title=None, notification_id=None: notes.append(("create", msg)))
    monkeypatch.setattr(persistent_notification, "async_dismiss",
                        lambda hass, notification_id: notes.append(("dismiss", notification_id)))
    entry = await _active_setup(hass)
    coord = entry.runtime_data
    await hass.services.async_call("select", "select_option", {
        "entity_id": "select.powerplanner_operating_mode", "option": "active"}, blocking=True)
    hass.states.async_set(f"{DSMR}_power_consumption", "unavailable")
    freezer.tick(timedelta(minutes=16))  # beyond the 15-minute hold of the last valid value
    coord.data.dispatch = Dispatch(Mode.CHARGE_GRID, False, -1500, coord.data.soc_kwh + 1.0)
    coord.update_setpoint()
    await hass.async_block_till_done()
    ctl = hass.states.get("sensor.powerplanner_control")
    assert ctl.state == "no_data"
    assert ctl.attributes["reason"].startswith("grid meter unavailable since")
    assert "plan not executed" in ctl.attributes["reason"]
    assert hass.states.get("sensor.powerplanner_setpoint").attributes["reason"].startswith("grid meter")
    c = marstek_battery("m1")["control"]
    assert (c["forcible"], "charge") not in writes, "no charging without the meter (safety rule kept)"
    assert notes == []  # not yet: a short outage does not notify

    freezer.tick(timedelta(minutes=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert notes and notes[0][0] == "create" and "grid meter unavailable" in notes[0][1]
    await coord.async_refresh()
    assert any("grid meter unavailable" in w for w in coord.data.warnings)

    hass.states.async_set(f"{DSMR}_power_consumption", "1.2", {"unit_of_measurement": "kW"})
    coord.update_setpoint()
    await hass.async_block_till_done()
    assert notes[-1][0] == "dismiss"
    assert hass.states.get("sensor.powerplanner_control").state in ("active", "mismatch")


async def test_active_mode_refused_while_other_ems_on(hass, amsterdam, writes) -> None:
    hass.states.async_set("switch.omnibattery_control", "on")
    entry = await _active_setup(hass)
    await hass.services.async_call("select", "select_option", {
        "entity_id": "select.powerplanner_operating_mode", "option": "active"}, blocking=True)
    await hass.async_block_till_done()
    entry.runtime_data.update_setpoint()
    await hass.async_block_till_done()
    st = hass.states.get("sensor.powerplanner_control")
    assert st.state == "refused" and "omnibattery" in st.attributes["reason"]
    assert writes == []


async def test_config_entities_are_separate_from_sensors(hass, amsterdam) -> None:
    from homeassistant.helpers import entity_registry as er
    await _active_setup(hass)
    reg = er.async_get(hass)
    cat = lambda e: reg.async_get(e).entity_category  # noqa: E731
    assert cat("select.powerplanner_operating_mode").value == "config"
    assert cat("number.powerplanner_min_margin_ct").value == "config"
    assert cat("sensor.powerplanner_terminal_value").value == "diagnostic"
    assert cat("sensor.powerplanner_mode") is None
    await hass.services.async_call("number", "set_value", {
        "entity_id": "number.powerplanner_min_margin_ct", "value": 5}, blocking=True)
    await hass.async_block_till_done()
    assert float(hass.states.get("number.powerplanner_min_margin_ct").state) == 5


async def test_standby_loss_measured_from_idle_soc_drift(hass: HomeAssistant, amsterdam, monkeypatch) -> None:
    """A day of idle SOC drift (41.5 -> 38.1 % in 24 h) gives ~7 W, published and planned with."""
    from homeassistant.core import State

    from custom_components.powerplanner.coordinator import PowerplannerCoordinator

    b = marstek_battery("m1")
    now = dt_util.utcnow()
    t0 = now - timedelta(hours=24.3)

    def fake_history(self, start, end, entity_ids):
        soc = [State(b["soc"], f"{41.5 - i / 10:.1f}", last_changed=t0 + timedelta(hours=24.3 * i / 34))
               for i in range(35)]
        return {b["soc"]: soc, b["power"]: [State(b["power"], "0", last_changed=t0)]}

    monkeypatch.setattr(PowerplannerCoordinator, "_history", fake_history)
    _register_tibber(hass)
    _marstek_states(hass, "m1", soc="38.1")
    _other_states(hass)
    await _setup(hass)
    st = hass.states.get("sensor.powerplanner_standby_loss")
    assert float(st.state) == pytest.approx(7.2, abs=0.15)
    assert st.attributes["stretches"] == 1 and st.attributes["units"][0]["watts"] == pytest.approx(7.2, abs=0.15)
    coord = hass.config_entries.async_entries(DOMAIN)[0].runtime_data
    assert coord.spec.standby_w == pytest.approx(7.2, abs=0.15)


async def test_standby_loss_without_history_is_zero_and_says_so(hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass)
    _marstek_states(hass, "m1")
    _other_states(hass)
    await _setup(hass)
    st = hass.states.get("sensor.powerplanner_standby_loss")
    assert float(st.state) == 0.0 and "not measured yet" in st.attributes["source"]


async def test_efficiency_measured_from_counters_and_manual_override(hass: HomeAssistant, amsterdam,
                                                                     monkeypatch) -> None:
    """Counter + SOC history between two full charges gives the round trip; `manual` keeps the
    setting. The window's own end (low SOC, drifting BMS estimate) must not be used."""
    from homeassistant.core import State

    from custom_components.powerplanner.coordinator import PowerplannerCoordinator

    b = marstek_battery("m1")
    now = dt_util.utcnow()
    t0, ta, tm, tb = (now - timedelta(days=d) for d in (9, 8, 5, 2))
    ch, dis = 30.0, 30.0 * 0.88  # full -> full: ch x e - dis / e = 0 with e^2 = 0.88
    # After the second full charge: 4 kWh out, SOC reported at 15 % although the counters say
    # 100 % - 4.0/e would be ~17 %: a drifting end that would push the result up (as on 12 Dec).

    def fake_history(self, start, end, entity_ids):
        def st(eid, pts):
            return [State(eid, f"{v:.4f}", last_changed=t) for t, v in pts]
        return {b["soc"]: st(b["soc"], [(t0, 50.0), (ta, 100.0), (tm, 40.0), (tb, 100.0), (now, 15.0)]),
                b["charge_counter"]: st(b["charge_counter"], [(t0, 160.0), (ta, 164.0), (tb, 164.0 + ch),
                                                             (now, 164.0 + ch)]),
                b["discharge_counter"]: st(b["discharge_counter"], [(t0, 140.0), (ta, 141.0),
                                                                   (tb, 141.0 + dis), (now, 145.0 + dis)]),
                b["power"]: [State(b["power"], "500", last_changed=t0)]}

    monkeypatch.setattr(PowerplannerCoordinator, "_history", fake_history)
    _register_tibber(hass)
    _marstek_states(hass, "m1")
    _other_states(hass)
    entry = await _setup(hass)
    eff = hass.states.get("sensor.powerplanner_efficiency")
    assert float(eff.state) == pytest.approx(88.0, abs=0.1)
    assert eff.attributes["source"] == "measured" and eff.attributes["setting_pct"] == 85.0
    coord = entry.runtime_data
    assert coord.spec.eta_rt == pytest.approx(0.88, abs=0.001)

    await hass.services.async_call("select", "select_option", {
        "entity_id": "select.powerplanner_efficiency_source", "option": "manual"}, blocking=True)
    await coord.async_refresh()
    await hass.async_block_till_done()
    eff = hass.states.get("sensor.powerplanner_efficiency")
    assert float(eff.state) == 85.0 and eff.attributes["source"] == "setting (manual)"
    assert eff.attributes["measured_pct"] == pytest.approx(88.0, abs=0.1)  # still shown


# ------------------------------------------------------------------ sizing mode (no battery yet)
async def _tibber_statistics(hass: HomeAssistant, days: int = 20, home: str = "home1") -> None:
    """Hourly Tibber statistics as the Tibber integration imports them: 0.6 kWh/h, 25 ct at
    night and 60 ct 17-21 h local, no feed-in."""
    from datetime import datetime, timedelta, timezone

    from homeassistant.components.recorder.models import StatisticMeanType
    from homeassistant.components.recorder.statistics import async_add_external_statistics
    from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

    end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    start = end - timedelta(days=days)
    for kind, unit, unit_class in (("consumption", "kWh", "energy"), ("totalcost", "EUR", None)):
        stats, total, t = [], 0.0, start
        while t < end:
            price = 0.60 if 17 <= (t + timedelta(hours=1)).hour < 21 else 0.25
            v = 0.6 if kind == "consumption" else 0.6 * price
            total += v
            stats.append({"start": t, "state": total, "sum": total})
            t += timedelta(hours=1)
        async_add_external_statistics(hass, {
            "mean_type": StatisticMeanType.NONE, "has_sum": True, "name": None, "source": "tibber",
            "statistic_id": f"tibber:energy_{kind}_{home}", "unit_class": unit_class,
            "unit_of_measurement": unit}, stats)
    await async_wait_recording_done(hass)


async def test_sizing_flow_and_result_from_tibber_statistics(hass: HomeAssistant, amsterdam) -> None:
    await _tibber_statistics(hass)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "sizing"})
    assert r["step_id"] == "sizing" and r["description_placeholders"]["homes"] == "1"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"sizing_source": "tibber_statistics"})
    assert r["step_id"] == "sizing_battery"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"max_units": 2})
    assert r["type"] is FlowResultType.CREATE_ENTRY
    assert r["data"]["entry_mode"] == "sizing" and r["data"]["tibber_statistics_home"] == "home1"
    await hass.async_block_till_done(wait_background_tasks=True)  # first run starts at set-up

    st = hass.states.get("sensor.powerplanner_sizing")
    assert st is not None and st.attributes["status"] == "idle", st.attributes.get("error")
    a = st.attributes
    assert a["coverage"]["days"] >= 19 and "Tibber" in a["source"]
    for sc in ("2026", "2027"):
        rows = a["scenarios"][sc]
        assert [x["units"] for x in rows] == [1, 2]
        assert rows[0]["cash_per_year_eur"] > 0  # 35 ct spread, 2.4 kWh evening load per day
    assert st.state == str(a["recommended_units"]["2027"])
    assert hass.states.get("sensor.powerplanner_mode") is None, "sizing entry has no planner entities"

    # A second sizing entry is refused; the button recomputes.
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "sizing"})
    assert r["type"] is FlowResultType.ABORT and r["reason"] == "already_configured"
    first = a["computed_at"]
    await hass.services.async_call("button", "press", {"entity_id": "button.powerplanner_sizing_run"}, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.powerplanner_sizing").attributes["computed_at"] != first


async def test_sizing_flow_requires_a_source(hass: HomeAssistant, amsterdam) -> None:
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "sizing"})
    assert r["description_placeholders"]["homes"] == "0"
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"sizing_source": "meter_statistics"})
    assert r["errors"] == {"base": "meter_statistics_incomplete"}


async def test_sizing_entry_next_to_a_planner_but_one_planner_only(hass: HomeAssistant, amsterdam) -> None:
    _register_tibber(hass)
    _marstek_states(hass, "m1")
    _other_states(hass)
    await _setup(hass)
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r2 = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "setup"})
    assert r2["type"] is FlowResultType.ABORT and r2["reason"] == "single_instance_allowed"
    r = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    r = await hass.config_entries.flow.async_configure(r["flow_id"], {"next_step_id": "sizing"})
    assert r["type"] is FlowResultType.FORM and r["step_id"] == "sizing"


async def test_efficiency_needs_two_full_charges(hass: HomeAssistant, amsterdam, monkeypatch) -> None:
    from homeassistant.core import State

    from custom_components.powerplanner.coordinator import PowerplannerCoordinator

    b = marstek_battery("m1")
    now = dt_util.utcnow()
    t0 = now - timedelta(days=9)

    def fake_history(self, start, end, entity_ids):
        def st(eid, a, z):
            return [State(eid, f"{a:.4f}", last_changed=t0), State(eid, f"{z:.4f}", last_changed=now)]
        return {b["soc"]: st(b["soc"], 40.0, 15.0), b["charge_counter"]: st(b["charge_counter"], 160.0, 190.0),
                b["discharge_counter"]: st(b["discharge_counter"], 140.0, 166.0),
                b["power"]: [State(b["power"], "500", last_changed=t0)]}

    monkeypatch.setattr(PowerplannerCoordinator, "_history", fake_history)
    _register_tibber(hass)
    _marstek_states(hass, "m1")
    _other_states(hass)
    entry = await _setup(hass)
    eff = hass.states.get("sensor.powerplanner_efficiency")
    assert float(eff.state) == 85.0 and "two full charges" in eff.attributes["measured_note"]
    assert entry.runtime_data.spec.eta_rt == pytest.approx(0.85)
