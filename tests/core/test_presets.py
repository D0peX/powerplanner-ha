from __future__ import annotations

from datetime import datetime, timezone

import pytest

from connectors.presets import dsmr_meter, forecast_solar, marstek_battery, marstek_units
from core.tariff import nl_profile


def _marstek(unit):
    b = marstek_battery(unit)
    return [v for v in b.values() if isinstance(v, str) and "." in v]


def test_marstek_units_detected_only_when_complete():
    ids = _marstek("m1") + _marstek("m2") + ["sensor.marstek_m3_battery_state_of_charge"]
    assert marstek_units(ids) == ["m1", "m2"]
    assert marstek_units(["sensor.other"]) == []


def test_dsmr_detected():
    p = "sensor.electricity_meter"
    ids = [f"{p}_power_consumption", f"{p}_power_production"] + \
          [f"{p}_energy_{d}_tarif_{i}" for d in ("consumption", "production") for i in (1, 2)]
    m = dsmr_meter(ids + ["sensor.heatpump_power_consumption"])
    assert m["import_power"] == f"{p}_power_consumption"
    assert m["export_counters"] == [f"{p}_energy_production_tarif_1", f"{p}_energy_production_tarif_2"]
    assert dsmr_meter(ids[:3]) is None


def test_forecast_solar_detected_with_plane_suffix():
    ids = ["sensor.energy_production_today_remaining_2", "sensor.energy_production_tomorrow_2",
           "sensor.power_highest_peak_time_tomorrow_2"]
    fs = forecast_solar(ids)
    assert fs["tomorrow"] == "sensor.energy_production_tomorrow_2" and "peak_today" not in fs


def test_nl_profile_modes():
    t26, t27 = datetime(2026, 7, 1, 12, tzinfo=timezone.utc), datetime(2027, 7, 1, 12, tzinfo=timezone.utc)
    auto = nl_profile()
    assert auto.export_price(0.05, t26) == auto.import_price(0.05, t26)
    assert auto.export_price(0.05, t27) == pytest.approx(0.0605)
    sim = nl_profile(netting_until_2027=False)
    assert sim.export_price(0.05, t26) == pytest.approx(0.0605)  # 2027 rules today
    assert nl_profile(export_vat=False).export_price(0.05, t27) == pytest.approx(0.05)


def test_marstek_reads_limits_from_readback_and_has_control():
    from connectors.presets import control_entities
    b = marstek_battery("m2")
    assert b["max_charge_entity"] == "sensor.marstek_m2_max_charge_power_number"
    ce = control_entities(b)
    assert "select.marstek_m2_forcible_charge_discharge" in ce and "sensor.marstek_m2_rs485_control_mode_number" in ce
