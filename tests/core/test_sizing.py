"""Battery sizing from hourly history (core/sizing.py)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.sizing import BatteryType, coverage, hourly_rows, scenario_rows, size, tibber_hourly

H = timedelta(hours=1)
T0 = datetime(2026, 1, 5, 23, 0, tzinfo=timezone.utc)  # Tue 6 Jan 00:00 local


def test_wear_follows_purchase_price_over_warranty_cycles():
    bt = BatteryType()  # EUR 1000, 6000 cycles, 5.12 kWh, DoD 0.9, eta 0.87
    assert bt.wear_eur_per_kwh == pytest.approx(1000 / (6000 * 5.12 * 0.9 * 0.87 ** 0.5))
    s = bt.spec(2)
    assert (s.capacity_kwh, s.max_charge_w, s.max_discharge_w, s.standby_w) == (10.24, 3000, 2000, 14)
    assert s.min_soc == pytest.approx(0.1)


def test_hourly_rows_split_hours_and_bridge_short_price_gaps():
    imp = {T0 + i * H: 1.0 for i in range(8)}
    exp = {T0 + H: 0.4}
    price = {T0: 0.30, T0 + 7 * H: 0.50}  # hours 1-3 bridged, 4-6: more than 3 h without price
    rows, skipped = hourly_rows(imp, exp, price)
    assert len(rows) == 5 * 4 and skipped == 3
    assert rows[4].imp == 0.25 and rows[4].exp == 0.1 and rows[4].p_imp == 0.30
    assert rows[-1].p_imp == 0.50 and rows[1].ts - rows[0].ts == timedelta(minutes=15)


def test_tibber_price_is_cost_over_consumption_and_profit_in_feed_in_hours():
    p = tibber_hourly({T0: 2.0, T0 + H: 0.01}, {T0: 0.80, T0 + H: 0.01})
    assert p == {T0: pytest.approx(0.40)}  # no consumption, no feed-in data: no price
    # Sunny hour: no consumption, 1.5 kWh feed-in credited EUR 0.30 -> 0.20 per kWh.
    p = tibber_hourly({T0: 2.0, T0 + H: 0.0}, {T0: 0.80, T0 + H: 0.0},
                      {T0: 0.0, T0 + H: 1.5}, {T0: 0.0, T0 + H: 0.30})
    assert p == {T0: pytest.approx(0.40), T0 + H: pytest.approx(0.20)}


def test_2027_rules_recover_market_and_reprice():
    rows, _ = hourly_rows({T0: 1.0}, {}, {T0: 0.30})
    r26 = scenario_rows(rows, "2026", 0.09161, 0.088, 0.0205, 0.21)[0]
    assert r26.p_exp == r26.p_imp == 0.30  # netting
    r27 = scenario_rows(rows, "2027", 0.09161, 0.088, 0.0205, 0.21)[0]
    market = 0.30 / 1.21 - 0.0205 - 0.09161
    assert r27.p_imp == pytest.approx((market + 0.0205 + 0.088) * 1.21)
    assert r27.p_exp == pytest.approx(market * 1.21)
    assert scenario_rows(rows, "2027", 0.09161, 0.088, 0.0205, 0.21, export_vat=False)[0].p_exp == pytest.approx(market)
    with pytest.raises(ValueError):
        scenario_rows(rows, "2030", 0, 0, 0, 0)


def _days(n: int, evening_price: float = 0.60):
    """n days: 0.25 ct night, a dear 17-21 h evening, 0.6 kWh/h load, no PV."""
    imp, price = {}, {}
    for i in range(n * 24):
        h = T0 + i * H
        local = (h + H).hour  # UTC+1
        imp[h] = 0.6
        price[h] = evening_price if 17 <= local < 21 else 0.25
    return hourly_rows(imp, {}, price)[0]


def test_coverage_reports_days_and_full_months():
    cov = coverage(_days(31))
    assert cov["days"] == 31 and cov["months_covered"] == ["2026-01"]
    assert coverage(_days(10))["months_covered"] == []


def test_too_little_history_gives_a_reason_not_a_number():
    res = size(_days(7), BatteryType(), 2)
    assert "error" in res and res["scenarios"] == {}


def test_size_ranks_units_and_flattens():
    res = size(_days(15), BatteryType(), 3, scenarios=("2026",))
    rows = res["scenarios"]["2026"]
    assert [r["units"] for r in rows] == [1, 2, 3]
    # 0.6 kW evening load for 4 h = 2.4 kWh/day: one unit covers it, more units add nothing.
    assert rows[0]["cash_per_year_eur"] > 50
    assert rows[1]["extra_vs_one_less_eur"] < rows[0]["extra_vs_one_less_eur"] * 0.2
    assert rows[0]["payback_years"] and rows[0]["life_years"] <= 10
    assert res["recommended_units"]["2026"] == 1
    assert res["coverage"]["days"] == 15


def test_no_spread_recommends_nothing():
    res = size(_days(15, evening_price=0.25), BatteryType(), 1, scenarios=("2026",))
    r = res["scenarios"]["2026"][0]
    assert r["cash_per_year_eur"] <= 0 and r["payback_years"] is None
    assert res["recommended_units"]["2026"] == 0
