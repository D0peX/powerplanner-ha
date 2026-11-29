"""Dynamic-programming planner over SOC (CLAUDE.md section 5).

State: usable energy above the floor, discretised in soc_step_kwh (DC side).
Action per quarter: change of stored energy dk steps (one direction per quarter, so a
planned quarter never charges and discharges at the same time).
Cost per quarter: p_imp * import - p_exp * export + wear * discharged.
Optimisation adds min_margin as a hurdle per discharged kWh, so a cycle only happens when it
beats wear + min_margin. Reported costs exclude the hurdle.

The marginal value of the cost-to-go (dV/dSOC) is published as `stored_value`: the forward
value of one more deliverable kWh in the battery.
"""

from __future__ import annotations

import math
from datetime import timedelta
from typing import List, Optional, Sequence, Tuple

from . import reasons as R
from .models import QUARTER_H, BatterySpec, Interval, Mode, Plan, PlannerConfig, QuarterPlan

_EPS = 1e-9


def _quantile(values: Sequence[float], q: float) -> float:
    s = sorted(values)
    if not s:
        return 0.0
    pos = q * (len(s) - 1)
    lo, hi = math.floor(pos), math.ceil(pos)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def _ct(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x * 100:.1f} ct"


class _Stage:
    """Physical result of one action in one quarter."""

    __slots__ = ("dk", "ac_in", "ac_out", "grid", "cost", "opt_cost")

    def __init__(self, dk: int, ac_in: float, ac_out: float, grid: float, cost: float, opt_cost: float):
        self.dk, self.ac_in, self.ac_out, self.grid, self.cost, self.opt_cost = dk, ac_in, ac_out, grid, cost, opt_cost


def _stage(iv: Interval, dk: int, step: float, bat: BatterySpec, min_margin: float) -> _Stage:
    de = dk * step
    ac_in = de / bat.eta_c if de > 0 else 0.0
    ac_out = -de * bat.eta_d if de < 0 else 0.0
    grid = iv.net_kwh + ac_in - ac_out
    energy_cost = iv.p_imp * max(grid, 0.0) - iv.p_exp * max(-grid, 0.0)
    cost = energy_cost + bat.wear_eur_per_kwh * ac_out
    return _Stage(dk, ac_in, ac_out, grid, cost, cost + min_margin * ac_out)


def _actions(iv: Interval, step: float, bat: BatterySpec, min_margin: float) -> List[_Stage]:
    max_ch_ac = bat.max_charge_w / 1000.0 * QUARTER_H
    max_dis_ac = bat.max_discharge_w / 1000.0 * QUARTER_H
    if not bat.allow_grid_export:
        max_dis_ac = min(max_dis_ac, iv.deficit_kwh)
    n_ch = int(math.floor(max_ch_ac * bat.eta_c / step + _EPS))
    n_dis = int(math.floor(max_dis_ac / bat.eta_d / step + _EPS))
    # Order by |dk| so ties resolve to the smaller action (prefer doing less).
    dks = [0]
    for i in range(1, max(n_ch, n_dis) + 1):
        if i <= n_dis:
            dks.append(-i)
        if i <= n_ch:
            dks.append(i)
    return [_stage(iv, dk, step, bat, min_margin) for dk in dks]


def plan(
    intervals: Sequence[Interval],
    battery: BatterySpec,
    soc_kwh: float,
    config: PlannerConfig = PlannerConfig(),
) -> Plan:
    """Plan all given quarters starting from the current stored energy soc_kwh (absolute)."""
    if not intervals:
        return Plan(partial_horizon=True)
    for a, b in zip(intervals, intervals[1:]):
        if b.start - a.start != timedelta(minutes=15):
            raise ValueError(f"intervals must be contiguous quarters (gap at {a.start})")

    bat, cfg = battery, config
    step, mm, wear = cfg.soc_step_kwh, cfg.min_margin_eur_per_kwh, battery.wear_eur_per_kwh
    K = int(math.floor(bat.usable_kwh / step + _EPS))
    T = len(intervals)
    k0 = min(max(int(round((soc_kwh - bat.e_min) / step)), 0), K)

    horizon_h = T * QUARTER_H
    partial = horizon_h < cfg.full_horizon_hours - _EPS

    # Terminal value per deliverable kWh: low percentile of import prices, net of wear + hurdle.
    tv = max(0.0, _quantile([iv.p_imp for iv in intervals], cfg.terminal_percentile) - wear - mm)
    tv_dc = tv * bat.eta_d

    actions = [_actions(iv, step, bat, mm) for iv in intervals]

    # Standby drain per quarter (DC kWh). Above the floor it costs stored energy: the cost-to-go
    # is read a fraction of a step lower (linear interpolation; the drain is far below one SOC
    # step). At the floor the device recharges from the grid: import price / eta_c.
    drain = bat.standby_w / 1000.0 * QUARTER_H
    frac = drain / step if step > 0 else 0.0
    floor_cost = [iv.p_imp * drain / bat.eta_c for iv in intervals]

    # Backward induction. C[t][k] = minimal (hurdled) cost from quarter t in state k.
    C: List[List[float]] = [[0.0] * (K + 1) for _ in range(T + 1)]
    C[T] = [-tv_dc * k * step for k in range(K + 1)]
    policy: List[List[int]] = [[0] * (K + 1) for _ in range(T)]
    for t in range(T - 1, -1, -1):
        acts, nxt, cur, pol = actions[t], C[t + 1], C[t], policy[t]
        if drain > 0:
            nxt = [nxt[0] + floor_cost[t]] + [nxt[j] + frac * (nxt[j - 1] - nxt[j]) for j in range(1, K + 1)]
        for k in range(K + 1):
            best, best_dk = math.inf, 0
            for a in acts:
                k2 = k + a.dk
                if k2 < 0 or k2 > K:
                    continue
                v = a.opt_cost + nxt[k2]
                if v < best - _EPS:
                    best, best_dk = v, a.dk
            cur[k], pol[k] = best, best_dk
    stage_by_dk = [{a.dk: a for a in acts} for acts in actions]

    def stored_value(t_next: int, k: int) -> float:
        """Forward value of one more deliverable kWh at the start of quarter t_next."""
        if K == 0:
            return 0.0
        row = C[t_next]
        lo, hi = max(k - 1, 0), min(k + 1, K)
        return -(row[hi] - row[lo]) / ((hi - lo) * step) / bat.eta_d

    # Forward pass.
    path: List[Tuple[int, _Stage]] = []
    k = k0
    for t in range(T):
        st = stage_by_dk[t][policy[t][k]]
        path.append((k, st))
        k += st.dk

    # Helpers for reasons and margins.
    def p_charge(iv: Interval) -> float:
        return iv.p_exp if iv.surplus_kwh > _EPS else iv.p_imp

    def p_dis(iv: Interval) -> Optional[float]:
        if iv.deficit_kwh > _EPS:
            return iv.p_imp
        return iv.p_exp if bat.allow_grid_export else None

    suffix_max_dis: List[Optional[float]] = [None] * (T + 1)
    for t in range(T - 1, -1, -1):
        cand = [x for x in (suffix_max_dis[t + 1], p_dis(intervals[t])) if x is not None]
        suffix_max_dis[t] = max(cand) if cand else None
    prefix_min_ch: List[Optional[float]] = [None] * (T + 1)
    for t in range(T):
        cand = [x for x in (prefix_min_ch[t], p_charge(intervals[t])) if x is not None]
        prefix_min_ch[t + 1] = min(cand)

    later_discharge = [False] * (T + 1)
    neg_absorb_ahead = [False] * (T + 1)
    for t in range(T - 1, -1, -1):
        iv, (_, st) = intervals[t], path[t]
        later_discharge[t] = later_discharge[t + 1] or st.dk < 0
        neg_absorb_ahead[t] = neg_absorb_ahead[t + 1] or (iv.p_exp < 0 and st.dk > 0)

    ch_tol = 0.5 * step / bat.eta_c
    dis_tol = 0.5 * step * bat.eta_d

    quarters: List[QuarterPlan] = []
    total = baseline = 0.0
    for t, (iv, (k_start, st)) in enumerate(zip(intervals, path)):
        k_end = k_start + st.dk
        sv = stored_value(t + 1, k_end)
        pc, pd = p_charge(iv), p_dis(iv)
        nxt_dis = suffix_max_dis[t + 1]
        as_charge = (nxt_dis - pc / bat.eta_rt - wear) if nxt_dis is not None else None
        prev_ch = prefix_min_ch[t]
        as_dis = (pd - prev_ch / bat.eta_rt - wear) if (pd is not None and prev_ch is not None) else None

        if st.dk < 0:
            mode = Mode.SELF_CONSUME if st.ac_out >= iv.deficit_kwh - dis_tol else Mode.DISCHARGE
            margin = as_dis
            if neg_absorb_ahead[t + 1]:
                reason = R.FREE_CAPACITY_FOR_NEG_PRICE
                expl = f"discharge now to free capacity for negative export prices later; keeping is worth {_ct(sv)}"
            else:
                reason = R.DISCHARGE_PEAK
                expl = f"avoid import at {_ct(pd)} (wear {_ct(wear)}); keeping a kWh is worth {_ct(sv)}"
        elif st.dk > 0:
            grid_part = st.ac_in - min(st.ac_in, iv.surplus_kwh)
            margin = as_charge
            if grid_part > ch_tol and grid_part > 0.5 * st.ac_in:  # mostly grid; a SOC-grid sliver stays PV
                mode, reason = Mode.CHARGE_GRID, R.CHARGE_CHEAPEST_WINDOW
                expl = f"charge at {_ct(iv.p_imp)}; a stored kWh is worth {_ct(sv)} later (eta_rt {bat.eta_rt:.3f})"
            else:
                mode, reason = Mode.ABSORB_PV, R.ABSORB_PV_BEFORE_DEARER
                expl = f"store PV instead of exporting at {_ct(iv.p_exp)}; a stored kWh is worth {_ct(sv)} later"
        else:
            mode = Mode.IDLE
            cands = [m for m in (as_charge, as_dis) if m is not None]
            margin = max(cands) if cands else None
            if k_start == 0 and iv.deficit_kwh > _EPS and as_dis is not None and as_dis >= mm:
                # Discharging would pay, but the battery is empty. If it would not pay, the
                # honest reason is the margin, not the floor.
                reason, expl = R.AT_SOC_FLOOR, f"battery at floor; discharging now would earn {_ct(as_dis)}/kWh"
            elif k_start == K and iv.surplus_kwh > _EPS:
                reason, expl = R.AT_SOC_CEILING, "battery full; PV surplus is exported"
            elif iv.surplus_kwh > _EPS:
                reason = R.EXPORT_BETTER_THAN_STORE
                expl = f"export at {_ct(iv.p_exp)} beats storing (stored kWh worth {_ct(sv)})"
            elif k_start > 0 and iv.deficit_kwh > dis_tol and later_discharge[t + 1]:
                reason = R.HOLD_FOR_LATER_PEAK
                expl = f"hold: a stored kWh is worth {_ct(sv)} later vs {_ct(pd)} now (wear {_ct(wear)})"
            elif k_start > 0 and iv.deficit_kwh > dis_tol and partial:
                reason = R.PARTIAL_HORIZON
                expl = (f"hold for after the known horizon ({horizon_h:.1f} h); "
                        f"terminal value {_ct(tv)} per kWh")
            else:
                reason = R.IDLE_MARGIN_TOO_LOW
                expl = (f"best round trip via this quarter {_ct(margin)}/kWh after wear {_ct(wear)} "
                        f"< min_margin {_ct(mm)}")

        base_grid = iv.net_kwh
        baseline += iv.p_imp * max(base_grid, 0.0) - iv.p_exp * max(-base_grid, 0.0)
        total += st.cost + (floor_cost[t] if k_end == 0 else 0.0)
        power_w = (st.ac_out - st.ac_in) / QUARTER_H * 1000.0
        quarters.append(QuarterPlan(
            start=iv.start,
            mode=mode,
            power_w=power_w,
            soc_start_kwh=bat.e_min + k_start * step,
            soc_end_kwh=bat.e_min + k_end * step,
            grid_kwh=st.grid,
            cost_eur=st.cost,
            margin_eur_per_kwh=margin,
            stored_value_eur_per_kwh=sv,
            reason=reason,
            explanation=expl,
        ))

    return Plan(
        quarters=quarters,
        partial_horizon=partial,
        terminal_value_eur_per_kwh=tv,
        total_cost_eur=total,
        baseline_cost_eur=baseline,
    )
