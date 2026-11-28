"""Planner scenarios from CLAUDE.md section 8 (numbers refer to that list)."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from conftest import make_intervals, reference_battery

from core import reasons as R
from core.models import QUARTER, Interval, Mode, PlannerConfig
from core.planner import plan


def charging(q) -> bool:
    return q.power_w < -1e-6


def discharging(q) -> bool:
    return q.power_w > 1e-6


# 1. Thin margin -> IDLE with a visible reason, not an empty plan.
def test_01_thin_margin_idles_with_reason():
    bat = reference_battery(wear_eur_per_kwh=0.0)
    prices = [0.33] * 8 + [0.41] * 2 + [0.33] * 6
    p = plan(make_intervals(prices, load=0.3), bat, soc_kwh=bat.e_min)
    assert all(q.mode == Mode.IDLE for q in p.quarters)
    cheap = p.quarters[0]
    assert cheap.reason == R.IDLE_MARGIN_TOO_LOW
    # 0.41 - 0.33/0.83 = 1.2 ct, shown in the explanation.
    assert abs(cheap.margin_eur_per_kwh - (0.41 - 0.33 / 0.83)) < 1e-9
    assert "1.2 ct" in cheap.explanation and "min_margin 3.0 ct" in cheap.explanation


# 2. Big spread: charge in the cheap block, discharge into the dearest quarters first.
def test_02_big_spread_charges_cheap_and_discharges_dearest():
    bat = reference_battery()
    cheap = [0.18] * 16
    dear = [0.45, 0.38] * 12  # 24 dear quarters, more than the battery can serve
    p = plan(make_intervals(cheap + dear, load=0.5), bat, soc_kwh=bat.e_min)
    qs = p.quarters
    assert not any(discharging(q) for q in qs[:16])
    assert not any(charging(q) for q in qs[16:])
    assert qs[15].soc_end_kwh > bat.e_max - 0.35  # charged (nearly) full
    top = [q for q, pr in zip(qs[16:], dear) if pr == 0.45]
    assert all(q.power_w > 900 for q in top), "every 0.45 quarter gets full discharge"
    assert qs[-1].soc_end_kwh < bat.e_min + 0.3  # emptied by the end


# 3. One direction per quarter, and power sign matches the mode's direction lock.
def test_03_direction_lock_per_mode():
    bat = reference_battery()
    prices = [0.20, 0.45, 0.22, 0.50, 0.19, 0.48] * 8
    pv = [0.0, 0.3, 0.0, 0.0, 0.4, 0.0] * 8
    p = plan(make_intervals(prices, load=0.3, pv=pv), bat, soc_kwh=2.5)
    for q in p.quarters:
        if q.mode in (Mode.CHARGE_GRID, Mode.ABSORB_PV):
            assert q.power_w < 0
        elif q.mode in (Mode.DISCHARGE, Mode.SELF_CONSUME):
            assert q.power_w > 0
        else:
            assert q.power_w == 0


# 4. Floor: at 12% with load and flat prices -> stays stopped.
def test_04_at_floor_stays_stopped():
    bat = reference_battery()
    p = plan(make_intervals([0.30] * 16, load=0.3), bat, soc_kwh=bat.e_min)
    assert all(q.power_w == 0 for q in p.quarters)
    assert all(q.reason == R.IDLE_MARGIN_TOO_LOW for q in p.quarters)  # flat: margin is the reason


def test_04b_at_floor_when_discharge_would_pay():
    bat = reference_battery()
    # Cheap quarters exist but are too short to matter before the first peak quarter.
    prices = [0.45] + [0.20] * 4 + [0.45] * 4
    p = plan(make_intervals(prices, load=0.3), bat, soc_kwh=bat.e_min)
    # Quarter 0 cannot discharge (empty) but later peaks show the margin exists.
    assert p.quarters[0].power_w == 0
    assert any(q.reason == R.CHARGE_CHEAPEST_WINDOW for q in p.quarters[1:5])


# 5. Cheaper quarter follows: do not charge now when charging later is cheaper.
def test_05_waits_for_cheaper_quarter():
    bat = reference_battery()
    prices = [0.25, 0.22, 0.20, 0.21] + [0.60] * 2 + [0.30] * 4
    p = plan(make_intervals(prices, load=0.25), bat, soc_kwh=bat.e_min)
    assert not charging(p.quarters[0])
    assert charging(p.quarters[2])


# 6. PV surplus now, dearer import later (post-saldering): store it, never export it cheap.
def test_06_absorb_pv_before_dearer():
    bat = reference_battery()
    n = 12
    prices = [0.25] * 4 + [0.40] * 8
    pv = [0.6] * 4 + [0.0] * 8
    p = plan(make_intervals(prices, load=0.1, pv=pv, p_exp=0.03), bat, soc_kwh=bat.e_min)
    for q in p.quarters[:4]:
        assert q.mode == Mode.ABSORB_PV and q.reason == R.ABSORB_PV_BEFORE_DEARER
    assert len(p.quarters) == n


# 6b. Export price beats the later value of storing -> export (idle), with a reason.
def test_06b_export_better_than_store():
    bat = reference_battery()
    prices = [0.40] * 4 + [0.42] * 4
    pv = [0.6] * 4 + [0.0] * 4
    p = plan(make_intervals(prices, load=0.1, pv=pv, p_exp=[0.40] * 4 + [0.42] * 4), bat, soc_kwh=bat.e_min)
    for q in p.quarters[:4]:
        assert q.mode == Mode.IDLE and q.reason == R.EXPORT_BETTER_THAN_STORE


# 7. Negative export price ahead with PV: free capacity before, absorb during.
def test_07_free_capacity_for_negative_price():
    bat = reference_battery()
    prices = [0.35] * 8 + [0.05] * 8 + [0.30] * 8
    p_exp = [0.35] * 8 + [-0.10] * 8 + [0.30] * 8
    pv = [0.0] * 8 + [0.8] * 8 + [0.0] * 8
    p = plan(make_intervals(prices, load=0.3, pv=pv, p_exp=p_exp), bat, soc_kwh=bat.e_max)
    assert any(q.reason == R.FREE_CAPACITY_FOR_NEG_PRICE for q in p.quarters[:8])
    # Capacity freed before the negative window is refilled during it.
    freed = p.quarters[0].soc_start_kwh - p.quarters[7].soc_end_kwh
    absorbed = p.quarters[15].soc_end_kwh - p.quarters[7].soc_end_kwh
    assert freed > 1.0 and abs(absorbed - freed) < 1e-9
    assert all(q.mode in (Mode.ABSORB_PV, Mode.IDLE) for q in p.quarters[8:16])


# 8. Partial horizon: energy is kept for after the horizon (terminal value), flagged.
def test_08_partial_horizon_flag_and_terminal_value():
    bat = reference_battery()
    prices = [0.30] * 24  # 6 h known, flat: nothing beats the terminal value
    p = plan(make_intervals(prices, load=0.3), bat, soc_kwh=3.0)
    assert p.partial_horizon
    assert p.terminal_value_eur_per_kwh > 0
    assert p.quarters[-1].soc_end_kwh > bat.e_min  # never dump to zero
    assert {q.reason for q in p.quarters} == {R.PARTIAL_HORIZON}


# 9. No night discharge when the morning is dearer and no cheaper charge comes first.
def test_09_keep_energy_for_expensive_morning():
    bat = reference_battery()
    night, morning = [0.36] * 28, [0.45] * 12
    p = plan(make_intervals(night + morning, load=0.4), bat, soc_kwh=bat.e_min + 2.0)
    assert not any(discharging(q) for q in p.quarters[:28])
    assert sum(q.power_w for q in p.quarters[28:]) > 0
    assert any(q.reason == R.HOLD_FOR_LATER_PEAK for q in p.quarters[:28])


# 10. Power cap: 1000 W discharge covers only part of a 2.4 kW load.
def test_10_power_cap_limits_deliverable_energy():
    bat = reference_battery()
    # Peak followed by cheaper quarters (a flat horizon would equal the terminal value: hold).
    p = plan(make_intervals([0.50] * 8 + [0.30] * 16, load=0.6), bat, soc_kwh=bat.e_max)
    for q in p.quarters[:8]:
        assert q.power_w <= 1000 + 1e-6
        assert q.mode == Mode.DISCHARGE
        assert q.grid_kwh > 0.6 - 0.25 - 1e-6  # the rest is still imported


# 11. Connector limits drive the plan: lower discharge limit -> lower planned power.
def test_11_connector_limits_change_plan():
    prices = [0.50] * 4 + [0.30] * 16
    p_hi = plan(make_intervals(prices, load=0.6), reference_battery(), soc_kwh=5.0)
    p_lo = plan(make_intervals(prices, load=0.6), reference_battery(max_discharge_w=500), soc_kwh=5.0)
    assert max(q.power_w for q in p_lo.quarters) <= 500 + 1e-6 < max(q.power_w for q in p_hi.quarters)


# 13. DST: 25 Oct 2026 has 100 quarters in Europe/Amsterdam.
def test_13_dst_day_has_100_quarters():
    tz = ZoneInfo("Europe/Amsterdam")
    start = datetime(2026, 10, 25, 0, 0, tzinfo=tz).astimezone(ZoneInfo("UTC"))
    end = datetime(2026, 10, 26, 0, 0, tzinfo=tz).astimezone(ZoneInfo("UTC"))
    n = int((end - start) / QUARTER)
    assert n == 100
    ivs = [Interval(start + i * QUARTER, 0.30 + 0.1 * (i % 7 == 0), 0.30, 0.3, 0.0) for i in range(n)]
    p = plan(ivs, reference_battery(), soc_kwh=3.0)
    assert len(p.quarters) == 100
    assert all(b.start - a.start == QUARTER for a, b in zip(p.quarters, p.quarters[1:]))


# 18. Post-saldering: discharge never exports to the grid.
def test_18_no_grid_export_from_discharge():
    bat = reference_battery()
    p = plan(make_intervals([0.40] * 8, load=0.1, p_exp=0.39), bat, soc_kwh=bat.e_max)
    assert all(q.grid_kwh >= -1e-9 for q in p.quarters)


# 19. Negative export price with PV: absorb instead of paying to export.
def test_19_negative_export_absorbs():
    bat = reference_battery()
    p = plan(make_intervals([0.05] * 4 + [0.25] * 4, load=0.1, pv=[0.6] * 4 + [0.0] * 4,
                            p_exp=[-0.05] * 4 + [0.03] * 4), bat, soc_kwh=bat.e_min)
    assert all(q.mode == Mode.ABSORB_PV for q in p.quarters[:4])


# 25. Sunk cost: energy bought dear is still discharged into the dearest remaining quarters.
def test_25_sunk_cost_does_not_block_discharge():
    bat = reference_battery()
    prices = [0.30, 0.32, 0.34, 0.36, 0.38] * 8
    p = plan(make_intervals(prices, load=0.3), bat, soc_kwh=bat.e_max)
    dear = [q for q, pr in zip(p.quarters, prices) if pr == 0.38]
    assert all(discharging(q) for q in dear)
    assert sum(1 for q in p.quarters if discharging(q)) > 0


# 26. Early-above-cost trap: hold at 06:00 (31 ct) for 08:00 (41 ct).
def test_26_hold_for_later_peak():
    bat = reference_battery()
    soc = bat.e_min + 1.66 / bat.eta_d  # 1.66 kWh deliverable, as in the CLAUDE.md example
    prices = [0.31] * 8 + [0.41] * 8
    p = plan(make_intervals(prices, load=0.4), bat, soc_kwh=soc)
    assert all(q.mode == Mode.IDLE and q.reason == R.HOLD_FOR_LATER_PEAK for q in p.quarters[:8])
    assert all(discharging(q) for q in p.quarters[8:14])


def test_stored_value_reflects_later_peak():
    bat = reference_battery()
    p = plan(make_intervals([0.31] * 8 + [0.41] * 8, load=0.4), bat, soc_kwh=bat.e_min + 1.0)
    # Before the peak a stored kWh is worth ~ 41 ct - wear - min_margin.
    sv = p.quarters[0].stored_value_eur_per_kwh
    assert abs(sv - (0.41 - 0.056 - 0.03)) < 0.01


def test_plan_reports_savings_vs_no_battery():
    bat = reference_battery()
    p = plan(make_intervals([0.18] * 16 + [0.45] * 16, load=0.5), bat, soc_kwh=bat.e_min)
    assert p.savings_eur > 0
    assert abs(p.baseline_cost_eur - sum(0.5 * pr for pr in [0.18] * 16 + [0.45] * 16)) < 1e-9


def test_rejects_gaps_and_naive_timestamps():
    import pytest
    from datetime import timezone

    ivs = make_intervals([0.3, 0.3])
    gap = [ivs[0], Interval(ivs[1].start + QUARTER, 0.3, 0.3)]
    with pytest.raises(ValueError):
        plan(gap, reference_battery(), 3.0)
    with pytest.raises(ValueError):
        Interval(datetime(2026, 1, 1), 0.3, 0.3)
    assert timedelta(minutes=15) == QUARTER and timezone.utc
