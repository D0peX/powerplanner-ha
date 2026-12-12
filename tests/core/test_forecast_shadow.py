from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from core.forecast import (build_intervals, build_load_profile, export_prices, local_midnight,
                           net_load_hourly, quarters_between)
from core.shadow import ShadowLog
from core.tariff import NL_DEFAULT

AMS = ZoneInfo("Europe/Amsterdam")
UTC = timezone.utc


def test_net_load_uses_battery_counters_not_p1_alone():
    t = datetime(2026, 11, 28, 17, tzinfo=UTC)
    # Import 0.2 kWh while the battery discharged 0.8: the house used 1.0 kWh.
    assert net_load_hourly({t: 0.2}, {t: 0.0}, {}, {t: 0.8}) == [(t, pytest.approx(1.0))]
    # Charging from grid 1.5 kWh with 2.0 imported: house 0.5.
    assert net_load_hourly({t: 2.0}, {}, {t: 1.5}, {}) == [(t, pytest.approx(0.5))]


def test_load_profile_median_per_local_hour_and_fallback():
    start = datetime(2026, 11, 20, tzinfo=AMS).astimezone(UTC)
    hourly = [(start + timedelta(hours=i), 1.0 if (i % 24) == 18 else 0.4) for i in range(24 * 3)]
    prof = build_load_profile(hourly, AMS)
    assert prof.days == 3
    assert prof.kwh_per_hour[18] == pytest.approx(1.0) and prof.kwh_per_hour[3] == pytest.approx(0.4)
    assert build_load_profile(hourly[:30], AMS) is None  # too little history


def test_export_prices_modes():
    t26 = datetime(2026, 12, 1, 12, tzinfo=UTC)
    t27 = datetime(2027, 1, 5, 12, tzinfo=UTC)
    imp27 = NL_DEFAULT.import_price(0.08, t27)
    pts = [(t26, 0.30), (t27, imp27)]
    tar = export_prices(pts, NL_DEFAULT, "tariff")
    assert tar[0] == pytest.approx(0.30)               # saldering: equal
    assert tar[1] == pytest.approx(0.08 * 1.21)        # 2027: market x VAT
    assert export_prices(pts, None, "equal") == [0.30, imp27]
    assert export_prices(pts, None, "zero") == [0.0, 0.0]


def test_build_intervals_and_quarters():
    now = datetime(2026, 11, 28, 18, 7, tzinfo=AMS)
    qs = quarters_between(now, local_midnight(now, AMS, 1))
    assert qs[0] == datetime(2026, 11, 28, 18, 0, tzinfo=AMS).astimezone(UTC) and len(qs) == 24
    ivs = build_intervals([(q, 0.3) for q in qs], [0.3] * len(qs), AMS, None, 0.125, {qs[0]: 0.05})
    assert ivs[0].pv_kwh == 0.05 and ivs[1].load_kwh == 0.125


def test_shadow_log_compares_plan_with_counters():
    log = ShadowLog()
    t0 = datetime(2026, 11, 28, 17, tzinfo=UTC)
    log.close_quarter(100.0, 50.0)
    log.open_quarter(t0, "DISCHARGE", 1000.0, 0.41)
    log.close_quarter(100.0, 50.25)           # 0.25 kWh discharged: matches the plan
    log.open_quarter(t0 + timedelta(minutes=15), "IDLE", 0.0, 0.33)
    log.close_quarter(100.3, 50.25)           # charged 0.3 although the plan said idle
    s = log.summary()
    assert s["quarters"] == 2 and s["direction_agreement"] == 0.5
    assert s["actual_discharge_kwh"] == pytest.approx(0.25) and s["actual_charge_kwh"] == pytest.approx(0.3)
    again = ShadowLog(entries=log.to_list())
    assert again.summary() == s


def test_agreement_uses_the_plan_not_the_executor_cap():
    log = ShadowLog()
    t0 = datetime(2026, 12, 8, 17, tzinfo=UTC)
    log.close_quarter(100.0, 50.0)
    log.open_quarter(t0, "DISCHARGE", 1000.0, 0.41, dp_power_w=600.0)  # window cap 1000 W, plan 600 W
    log.close_quarter(100.0, 50.15)
    assert log.summary()["planned_discharge_kwh"] == pytest.approx(0.15)
