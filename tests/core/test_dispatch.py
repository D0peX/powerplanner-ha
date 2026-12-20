"""Windows + budget + follow-the-load execution (core/dispatch.py)."""

from __future__ import annotations

from conftest import make_intervals, reference_battery

from core.dispatch import Dispatch, dispatch_for, execute_fixed, execute_quarter, windows
from core.models import Mode, PlannerConfig
from core.planner import plan

CFG = PlannerConfig(min_margin_eur_per_kwh=0.03)


def evening(load=0.5):
    """29 Nov 2026 in miniature: a plateau of near-equal peak prices, little energy stored."""
    prices = [0.37] * 8 + [0.425, 0.435, 0.432, 0.433, 0.435, 0.428, 0.434, 0.435, 0.435, 0.43] + [0.37] * 8
    return prices, make_intervals(prices, load=load)


def test_plateau_becomes_one_window_with_floor():
    bat = reference_battery(wear_eur_per_kwh=0.039, eta_rt=0.85)
    prices, ivs = evening()
    soc = bat.e_min + 1.4
    p = plan(ivs, bat, soc, CFG)
    planned = [i for i, q in enumerate(p.quarters) if q.power_w > 1]
    assert planned and len(planned) < 10, "energy-limited: the plan picks some peak quarters"
    ws = [w for w in windows(p, ivs, bat, 0.03, tol=0.01) if w.kind == "discharge"]
    assert len(ws) == 1
    w = ws[0]
    assert w.start <= p.quarters[planned[0]].start and w.end > p.quarters[planned[-1]].start
    # every peak quarter within 1 ct of the cheapest planned one is inside the window
    th = min(prices[i] for i in planned) - 0.01
    for q, pr in zip(p.quarters, prices):
        if pr >= th and pr > 0.4:
            assert w.contains(q.start)
    assert abs(w.limit_kwh - p.quarters[planned[-1]].soc_end_kwh) < 1e-9


def test_follow_never_exports_and_carries_energy_over():
    bat = reference_battery(wear_eur_per_kwh=0.039, eta_rt=0.85)
    _, ivs = evening()
    p = plan(ivs, bat, bat.e_min + 1.4, CFG)
    ws = windows(p, ivs, bat, 0.03)
    i = next(i for i, q in enumerate(p.quarters) if q.power_w > 1)
    d = dispatch_for(p, ws, i, bat)
    assert d.follow and d.mode == Mode.DISCHARGE and d.power_w == bat.max_discharge_w
    soc = bat.e_min + 1.4
    # real load lower than the forecast: follow covers only the load, fixed exports the rest
    _, out_follow = execute_quarter(d, 0.10, soc, bat)
    _, out_fixed = execute_fixed(p.quarters[i].power_w, soc, bat)
    assert abs(out_follow - 0.10) < 1e-9
    assert out_fixed > 0.2  # 0.2 kWh would be pushed to the grid / not used
    # real load higher: follow uses the full 1000 W (no 922 W quantisation)
    _, out_high = execute_quarter(d, 0.6, soc, bat)
    assert abs(out_high - 0.25) < 1e-9


def test_follow_stops_at_window_floor():
    bat = reference_battery()
    d = Dispatch(Mode.DISCHARGE, True, 1000, bat.e_min + 1.0)
    _, out = execute_quarter(d, 0.6, bat.e_min + 1.05, bat)
    assert abs(out - 0.05 * bat.eta_d) < 1e-9
    _, out = execute_quarter(d, 0.6, bat.e_min + 1.0, bat)
    assert out == 0.0


def test_absorb_follow_takes_only_surplus_never_grid():
    bat = reference_battery()
    d = Dispatch(Mode.ABSORB_PV, True, -bat.max_charge_w, bat.e_max)
    inp, out = execute_quarter(d, -0.2, bat.e_min + 1, bat)  # 0.2 kWh surplus
    assert abs(inp - 0.2) < 1e-9 and out == 0.0
    inp, _ = execute_quarter(d, 0.3, bat.e_min + 1, bat)  # no surplus -> no grid charging
    assert inp == 0.0


def test_absorb_window_from_pv_plan():
    bat = reference_battery(wear_eur_per_kwh=0.02)
    n = 24
    prices = [0.30] * 16 + [0.40] * 8  # grid charging does not pay, PV does
    pv = [0.0] * 8 + [0.5] * 8 + [0.0] * 8
    ivs = make_intervals(prices, load=0.2, pv=pv, p_exp=[0.03] * n)
    p = plan(ivs, bat, bat.e_min, CFG)
    ws = windows(p, ivs, bat, 0.03)
    ab = [w for w in ws if w.kind == "absorb"]
    assert ab and all(ivs[8].start <= w.start and w.end <= ivs[16].start for w in ab)
    k = next(i for i, q in enumerate(p.quarters) if ab[0].contains(q.start))
    assert p.quarters[k].mode == Mode.ABSORB_PV
    d = dispatch_for(p, ws, k, bat)
    assert d.follow and d.power_w < 0


def test_idle_quarter_absorbs_unforecast_pv_when_worth_it():
    """Forecast saw no PV; real surplus appears. Export 3 ct, a stored kWh is worth more later."""
    bat = reference_battery(wear_eur_per_kwh=0.02)
    prices = [0.30] * 16 + [0.45] * 8
    ivs = make_intervals(prices, load=0.2, p_exp=[0.03] * 24)
    p = plan(ivs, bat, bat.e_min + 1.0, CFG)
    d = dispatch_for(p, windows(p, ivs, bat, 0.03), 2, bat, ivs)
    assert d.follow and d.power_w < 0 and d.limit_kwh == bat.e_max
    assert d.note.startswith("If there is PV surplus, it is stored: export 3.0 ct < stored value")
    inp, out = execute_quarter(d, -0.3, bat.e_min + 1.0, bat)  # unexpected 0.3 kWh surplus
    assert abs(inp - 0.3) < 1e-9 and out == 0.0
    assert execute_quarter(d, 0.2, bat.e_min + 1.0, bat) == (0.0, 0.0)  # no surplus: nothing


def test_no_opportunistic_absorb_when_export_pays_more():
    bat = reference_battery()
    prices = [0.30] * 24
    ivs = make_intervals(prices, load=0.2)  # export = import (netting): storing never pays
    p = plan(ivs, bat, bat.e_min + 1.0, CFG)
    d = dispatch_for(p, windows(p, ivs, bat, 0.03), 2, bat, ivs)
    assert not d.follow and d.power_w == 0
    # The reason is visible, with the numbers (netting: export earns the import price).
    assert d.note.startswith("If there is PV surplus, it is exported: export 30.0 ct >= stored value")
    assert f"x eta {bat.eta_rt:.2f}" in d.note


def test_export_bias_grows_only_when_export_is_worth_little():
    from core.dispatch import MAX_BIAS_FACTOR, export_bias_factor

    assert export_bias_factor(0.40, 0.40, 0.33) == 1.0  # netting: exporting loses nothing
    f = export_bias_factor(0.40, 0.05, 0.30)  # 2027: export loses 25 ct, import costs 10 ct
    assert 2.0 < f < MAX_BIAS_FACTOR
    assert export_bias_factor(0.40, -0.02, 0.40) == MAX_BIAS_FACTOR  # import costs nothing extra


def test_follower_applies_the_bias_factor():
    from core.dispatch import Dispatch
    from core.follow import FollowerConfig, LoadFollower
    from core.models import BatterySpec, Mode

    bat = BatterySpec(5.12, 0.12, 1.0, 1500, 1000, 0.87, 0.04)
    prof = FollowerConfig(bias_w=25, deadband_w=0, max_step_w=5000, smoothing=1.0, min_interval_s=0)
    base = LoadFollower(bat, prof).update(Dispatch(Mode.DISCHARGE, True, 1000, 1.0), 600, 0, 3.0)
    wide = LoadFollower(bat, prof).update(Dispatch(Mode.DISCHARGE, True, 1000, 1.0, bias_factor=2.4), 600, 0, 3.0)
    assert base.watts == 575 and abs(wide.watts - (600 - 60)) < 1e-6


def test_absorb_window_tops_up_from_the_grid_only_when_a_grid_kwh_is_worth_storing():
    """Backtest Jan-Oct 2026 (netting): a forecast PV surplus that did not come left the battery
    emptier than charging from cheap midday grid prices; the absorb window now charges at least
    the planned power when the normal charge rule allows it."""
    from core.dispatch import grid_topup_w
    from core.follow import LoadFollower
    bat = reference_battery(eta_rt=0.87)
    # stored value 40 ct: storing a 25 ct grid kWh pays (25 < 40 x 0.87 - 3 = 31.8), a 33 ct one not
    assert grid_topup_w(1200, 0.25, 0.40, bat, 0.03) == 1200
    assert grid_topup_w(1200, 0.33, 0.40, bat, 0.03) == 0.0
    assert grid_topup_w(0.0, 0.10, 0.40, bat, 0.03) == 0.0  # nothing planned: nothing bought
    d = Dispatch(Mode.ABSORB_PV, True, -bat.max_charge_w, bat.e_max, min_charge_w=1200)
    ac_in, _ = execute_quarter(d, 0.05, bat.e_min + 1.0, bat)  # no surplus at all (house imports)
    assert abs(ac_in - 0.3) < 1e-9  # planned 1200 W for a quarter, from the grid
    ac_in, _ = execute_quarter(d, -0.35, bat.e_min + 1.0, bat)  # more PV than planned: take the PV
    assert abs(ac_in - 0.35) < 1e-9
    f = LoadFollower(bat)
    for _ in range(20):
        sp = f.update(d, 200.0, f.last, bat.e_min + 1.0)  # 200 W import, battery output fed back
    assert sp.reason == "absorb_topup" and sp.watts == -1200
    no_topup = Dispatch(Mode.ABSORB_PV, True, -bat.max_charge_w, bat.e_max)
    assert execute_quarter(no_topup, 0.05, bat.e_min + 1.0, bat)[0] == 0.0  # unchanged without it
