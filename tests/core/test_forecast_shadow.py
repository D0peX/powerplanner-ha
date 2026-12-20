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


def test_forecast_is_logged_and_compared_with_the_meter():
    """Step 1 of the forecast plan: the planner's net-load assumption per quarter next to what the
    meter measured, so forecast errors become visible per part of the day."""
    t0 = datetime(2026, 12, 20, 13, 0, tzinfo=UTC)  # 14:00 local: "day 10-16"
    log = ShadowLog()
    log.close_quarter(10.0, 5.0, 1000.0, 200.0)
    log.open_quarter(t0, "IDLE", 0, 0.37, forecast_load_kwh=0.10, forecast_pv_kwh=0.15)
    log.close_quarter(10.0, 5.0, 1000.27, 200.0)  # measured 0.27 kWh import, battery idle
    log.open_quarter(t0 + timedelta(minutes=15), "IDLE", 0, 0.37)  # no forecast logged (older version)
    h = log.history(t0)
    assert h[0]["forecast_load_w"] == -200 and h[0]["load_w"] == 1080  # forecast surplus, real import
    assert h[1]["forecast_load_w"] is None
    err = log.forecast_error(AMS)
    assert err["all"]["quarters"] == 1
    assert err["day 10-16"]["bias_kwh_h"] == pytest.approx(-1.28)  # forecast 1.28 kWh/h too low
    assert "evening 16-22" not in err and err["bands"][0] == "night 0-6"
    restored = ShadowLog(entries=log.to_list())
    assert restored.entries[0].forecast_pv_kwh == 0.15  # survives storage


def test_profile_variants():
    from core.forecast import ProfileMethod
    t = datetime(2026, 6, 1, 0, tzinfo=UTC)
    hourly = [(t + timedelta(hours=i), (-0.5 if (t + timedelta(hours=i)).astimezone(AMS).hour == 13 else 1.0)
               + (i // 24) * 0.01) for i in range(24 * 14)]
    clip = build_load_profile(hourly, AMS)
    signed = build_load_profile(hourly, AMS, method=ProfileMethod(clip=False))
    assert clip.kwh_per_hour[13] == 0.0 and signed.kwh_per_hour[13] < 0  # typical surplus kept
    trim = build_load_profile(hourly, AMS, method=ProfileMethod("trim"))
    assert trim.kwh_per_hour[3] == pytest.approx(1.065, abs=0.01)
    split = build_load_profile(hourly, AMS, method=ProfileMethod(daytype=True))
    sat = datetime(2026, 6, 13, 10, tzinfo=UTC)  # Saturday
    assert split.weekend is not None and split.quarter_kwh(sat, AMS, 0.0) == split.weekend[12] / 4
    assert ProfileMethod("trim", 14, clip=False).name == "trim14-signed"


def test_net_load_band_from_the_profile_window():
    """Step 4: P10/P90 of the same window around the P50 profile; PV P90 (low PV) widens the high side."""
    t = datetime(2026, 12, 1, 0, tzinfo=UTC)
    hourly = [(t + timedelta(hours=i), 1.0 + (i // 24) * 0.1) for i in range(24 * 7)]  # 1.0 .. 1.6
    prof = build_load_profile(hourly, AMS)
    assert prof.low[5] == pytest.approx(1.06) and prof.high[5] == pytest.approx(1.54)
    q = datetime(2026, 12, 8, 11, tzinfo=UTC)
    iv = build_intervals([(q, 0.3)], [0.3], AMS, prof, 0.25, {q: 0.2}, pv_p90_fraction=0.3)[0]
    assert iv.load_kwh == pytest.approx(0.325)  # median 1.3 / 4
    assert iv.net_p10_kwh == pytest.approx(1.06 / 4 - 0.2)
    assert iv.net_p90_kwh == pytest.approx(1.54 / 4 - 0.06)
    assert iv.net_p10_kwh < iv.net_kwh < iv.net_p90_kwh


def test_live_profile_adds_the_logged_pv_forecast_back_before_subtracting_it_again():
    """v2 load forecast: the history of net load already has PV in it; adding the PV forecast that
    was logged for those hours gives an estimated load, so the plan subtracts PV only once."""
    from core.forecast import LIVE_PROFILE, PVHistory, estimated_load_hourly
    t0 = datetime(2026, 6, 1, 0, tzinfo=UTC)
    pv = PVHistory()
    net = []
    for i in range(24 * 14):
        t = t0 + timedelta(hours=i)
        sun = 0.8 if t.astimezone(AMS).hour == 13 else 0.0  # 0.8 kWh PV at 13:00 local every day
        for k in range(4):
            pv.record(t + timedelta(minutes=15 * k), sun / 4)
        pv.record(t, sun / 4)  # recording a quarter twice (restart) does not count it twice
        net.append((t, 1.0 - sun))  # house uses 1.0 kWh every hour
    old = build_load_profile(net, AMS)
    new = build_load_profile(estimated_load_hourly(net, pv.hourly()), AMS, method=LIVE_PROFILE)
    assert old.kwh_per_hour[13] == pytest.approx(0.2)  # v1: PV already inside, subtracted again later
    assert new.kwh_per_hour[13] == pytest.approx(1.0)  # v2: the load itself
    q = datetime(2026, 6, 15, 11, 0, tzinfo=UTC)  # 13:00 local tomorrow, forecast 0.2 kWh PV
    iv = build_intervals([(q, 0.25)], [0.25], AMS, new, 0.25, {q: 0.2})[0]
    assert iv.net_kwh == pytest.approx(0.05)  # 0.25 load - 0.2 PV, not 0.05 - 0.2
    pv.prune(datetime(2026, 6, 15, tzinfo=UTC), 7)
    assert min(datetime.fromisoformat(k) for k in pv.to_dict()) >= datetime(2026, 6, 8, tzinfo=UTC)
    assert PVHistory(pv.to_dict()).hourly() == pv.hourly()  # survives storage
