"""Standby drain: measurement from idle SOC drift, and its effect on the plan."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from conftest import make_intervals, reference_battery

from core import reasons as R
from core.models import PlannerConfig
from core.planner import plan
from core.standby import estimate_standby_w

T0 = datetime(2026, 11, 28, 17, 40, tzinfo=timezone.utc)
CAP = 5.12
FLOOR = 0.12 * CAP


def soc_steps(start_pct: float, end_pct: float, hours: float, t0: datetime = T0):
    """SOC reported in 0.1 % steps, falling linearly (like the Marstek register)."""
    n = round((start_pct - end_pct) * 10)
    return [(t0 + timedelta(hours=hours * i / n), (start_pct - i / 10) / 100 * CAP) for i in range(n + 1)]


def test_reference_install_idle_day_gives_about_7w():
    # 28-29 Nov 2026: 41.5 -> 38.1 % in 24.3 h with AC power 0 W.
    soc = soc_steps(41.5, 38.1, 24.3)
    est = estimate_standby_w(soc, [(T0, 0.0)], FLOOR, end=T0 + timedelta(hours=24.3))
    assert est is not None and est.stretches == 1
    assert est.watts == pytest.approx(7.16, abs=0.1)


def test_active_periods_split_stretches_and_short_ones_are_ignored():
    soc = soc_steps(60.0, 50.0, 30.0)
    power = [(T0, 0.0), (T0 + timedelta(hours=2), 900.0),  # 2 h idle: too short
             (T0 + timedelta(hours=3), 0.0)]               # 27 h idle until end
    est = estimate_standby_w(soc, power, FLOOR, end=T0 + timedelta(hours=30))
    assert est.stretches == 1 and est.hours == pytest.approx(27.0)


def test_stretch_ending_at_floor_or_rising_soc_is_skipped():
    at_floor = soc_steps(14.0, 12.0, 14.0)  # device may recharge itself at the floor
    est = estimate_standby_w(at_floor, [(T0, 0.0)], FLOOR, end=T0 + timedelta(hours=14))
    assert est is None
    rising = [(T0, 2.0), (T0 + timedelta(hours=5), 2.1)]
    assert estimate_standby_w(rising, [(T0, 0.0)], FLOOR, end=T0 + timedelta(hours=8)) is None


def test_unavailable_power_ends_a_stretch():
    soc = soc_steps(60.0, 55.0, 20.0)
    power = [(T0, 0.0), (T0 + timedelta(hours=4), None), (T0 + timedelta(hours=10), 0.0)]
    est = estimate_standby_w(soc, power, FLOOR, end=T0 + timedelta(hours=20))
    assert est.stretches == 2 and est.hours == pytest.approx(14.0)


def _hold_case(later: float, standby_w: float):
    # 0.25 kWh above the floor, 46 ct now, 13 h of 30 ct, then `later`. Charging is disabled so
    # the only choice is: discharge now or hold through 13 h of drain.
    bat = reference_battery(wear_eur_per_kwh=0.0, standby_w=standby_w, max_charge_w=0)
    prices = [0.46] + [0.30] * 52 + [later]
    return plan(make_intervals(prices, load=0.3, p_exp=0.0), bat, soc_kwh=bat.e_min + 0.25,
                config=PlannerConfig(min_margin_eur_per_kwh=0.0))


def test_drain_makes_a_long_hold_for_a_slightly_dearer_peak_lose():
    without = _hold_case(0.47, 0.0)
    assert without.quarters[0].reason == R.HOLD_FOR_LATER_PEAK and without.quarters[-1].power_w > 900
    with_drain = _hold_case(0.47, 7.2)
    assert with_drain.quarters[0].reason == R.DISCHARGE_PEAK
    # Holding costs 13 h x 7.2 W = 0.094 kWh of stored energy; it also lowers the stored value.
    assert with_drain.quarters[0].stored_value_eur_per_kwh < without.quarters[0].stored_value_eur_per_kwh


def test_drain_does_not_block_a_hold_for_a_much_dearer_peak():
    p = _hold_case(0.60, 7.2)
    assert p.quarters[0].reason == R.HOLD_FOR_LATER_PEAK and p.quarters[-1].power_w > 900


def test_floor_recharge_is_counted_in_plan_cost():
    bat0 = reference_battery(standby_w=0.0)
    bat7 = reference_battery(standby_w=7.2)
    ivs = make_intervals([0.30] * 8, load=0.3)
    a, b = plan(ivs, bat0, soc_kwh=bat0.e_min), plan(ivs, bat7, soc_kwh=bat7.e_min)
    extra = 8 * 0.30 * 7.2 / 1000 * 0.25 / bat7.eta_c
    assert b.total_cost_eur - a.total_cost_eur == pytest.approx(extra)
