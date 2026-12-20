"""From plan to execution: windows with an energy budget, executed by following the load.

Pure Python, never import homeassistant.

The DP plans energy per quarter on a *forecast* of net load. Executing that as a fixed power
per quarter has two problems: when the real load is lower, the battery exports (worth little
after netting ends); when it is higher, the battery could have covered more. And with many
near-equal prices the plan scatters single quarters, which only adds switching.

So the plan is turned into **windows**:

- discharge window: the planned discharge quarters plus neighbouring quarters whose import
  price is at most `tol` below the cheapest planned discharge quarter in the window (and still
  worth more than keeping the energy). Inside, the battery follows the household load (never
  exports), down to a **floor**: the SOC the plan wants to keep after the window.
- absorb window: same for PV surplus with the export price, up to a **ceiling**. When the
  plan's charge for a quarter is worth buying from the grid too (import price below the stored
  value x eta_rt minus min_margin, the normal charge rule), the executor charges at least the
  planned power and takes the shortfall from the grid (`min_charge_w`): if the forecast PV does not
  come, the battery is not left emptier than a grid-charge plan would have made it. Backtest
  Jan-Oct 2026 (netting): a profile that forecasts PV surplus lost EUR 6-12 without this, because
  the plan absorbed forecast PV instead of charging from cheap midday grid prices.

Energy not used in one quarter simply stays for the next quarter of the window; the rolling
re-plan (every quarter) moves what is left after the window. The cost of following the load
instead of the exact plan is bounded by `tol` per kWh.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Sequence, Tuple

from .models import QUARTER, QUARTER_H, BatterySpec, Interval, Mode, Plan

_W = 1.0  # power below this counts as zero


@dataclass(frozen=True)
class Window:
    kind: str  # "discharge" | "absorb"
    start: datetime
    end: datetime  # exclusive
    limit_kwh: float  # discharge: SOC floor; absorb: SOC ceiling (absolute, DC kWh)
    threshold_eur: float  # cheapest import price (discharge) / dearest export price (absorb) allowed
    planned_kwh: float  # AC energy the plan moves inside the window

    def contains(self, ts: datetime) -> bool:
        return self.start <= ts < self.end

    def to_dict(self) -> dict:
        return {"kind": self.kind, "start": self.start.isoformat(), "end": self.end.isoformat(),
                "limit_kwh": round(self.limit_kwh, 2), "threshold_ct": round(self.threshold_eur * 100, 1),
                "planned_kwh": round(self.planned_kwh, 2)}


@dataclass(frozen=True)
class Dispatch:
    """What the executor does in one quarter."""

    mode: Mode
    follow: bool  # True: follow P1 (discharge to load / absorb surplus); False: fixed power
    power_w: float  # fixed: planned power (+ discharge); follow: max power in that direction
    limit_kwh: Optional[float]  # follow discharge: floor; follow absorb: ceiling; fixed: planned SOC end
    window: Optional[Window] = None
    note: str = ""  # idle quarters: what happens to unforecast PV surplus, and why
    bias_factor: float = 1.0  # follow discharge: multiplies the residual-import bias (export_bias_factor)
    min_charge_w: float = 0.0  # follow absorb: charge at least this, the rest from the grid (top-up)


MAX_BIAS_FACTOR = 3.0


def export_bias_factor(p_imp: float, p_exp: float, keep_value: float) -> float:
    """How much more residual import the follower should keep while discharging.

    Load swings (heat-pump cycling) make the follower overshoot: for a moment battery energy goes
    to the grid. Measured on the reference install (3-12 Dec 2026): 1.4 of 25.7 kWh discharged
    (5.5 %), plus ~2.5 kWh import while the battery could have given more. The bias trades the two:
      exporting 1 kWh of battery energy loses  keep_value - p_exp   (stored energy sold cheap)
      importing 1 kWh instead               costs p_imp - keep_value (would have been covered)
    With netting (p_exp = p_imp) exporting loses nothing: factor 1 (bias unchanged). From 2027
    export is worth little and the factor grows with the share of the export loss, up to 3x.
    keep_value: what a delivered kWh is worth when kept (stored value per AC kWh). Starting values,
    to be tuned on real 2027 export prices.
    """
    lose_export = max(keep_value - p_exp, 0.0)
    lose_import = max(p_imp - keep_value, 0.0)
    if lose_export <= 0.0:
        return 1.0
    share = lose_export / (lose_export + lose_import) if lose_export + lose_import > 0 else 1.0
    return 1.0 + (MAX_BIAS_FACTOR - 1.0) * share


def windows(plan: Plan, intervals: Sequence[Interval], battery: BatterySpec,
            min_margin: float, tol: float = 0.01) -> List[Window]:
    """Discharge and absorb windows derived from the plan (see module docstring)."""
    qs = plan.quarters
    ivs = {i.start: i for i in intervals}
    n = len(qs)
    if n == 0:
        return []
    price = [ivs[q.start].p_imp if q.start in ivs else 0.0 for q in qs]
    pexp = [ivs[q.start].p_exp if q.start in ivs else 0.0 for q in qs]
    dis = [q.power_w > _W for q in qs]
    chg = [q.power_w < -_W for q in qs]
    # Charging mostly from forecast PV surplus counts as absorbing, even if the SOC grid makes the
    # plan take a sliver from the grid (the executor then takes only the real surplus).
    absorb = [c and q.start in ivs and ivs[q.start].surplus_kwh >= 0.5 * (-q.power_w) * QUARTER_H / 1000
              for c, q in zip(chg, qs)]
    wear = battery.wear_eur_per_kwh
    out: List[Window] = []

    def build(kind: str, member: List[bool], blocked: List[bool], key: List[float]) -> None:
        # key: price as "goodness" (higher = better quarter for this action)
        runs: List[Tuple[int, int, float]] = []  # first, last planned member, threshold
        for t in range(n):
            if not member[t]:
                continue
            if runs:
                a, b, th = runs[-1]
                th2 = min(th, key[t])
                if all(not blocked[u] and key[u] >= th2 - tol for u in range(b + 1, t)):
                    runs[-1] = (a, t, th2)
                    continue
            runs.append((t, t, key[t]))
        taken = [False] * n
        for a, b, th in runs:
            for u in range(a, b + 1):
                taken[u] = True
        for a, b, th in runs:
            keep_after = qs[b].stored_value_eur_per_kwh  # value of energy kept past the window

            def ok(u: int) -> bool:
                if taken[u] or blocked[u] or key[u] < th - tol:
                    return False
                if kind == "discharge":  # still worth more than keeping it
                    return price[u] - wear - min_margin >= keep_after - tol
                return qs[u].start in ivs and ivs[qs[u].start].surplus_kwh > 0  # only where PV is expected

            lo, hi = a, b
            while lo - 1 >= 0 and ok(lo - 1):
                lo -= 1
                taken[lo] = True
            while hi + 1 < n and ok(hi + 1):
                hi += 1
                taken[hi] = True
            moved = sum(abs(qs[u].power_w) * QUARTER_H / 1000 for u in range(lo, hi + 1) if member[u])
            limit = qs[b].soc_end_kwh
            thr = th - tol if kind == "discharge" else -(th - tol)
            out.append(Window(kind, qs[lo].start, qs[hi].start + QUARTER, limit, thr, moved))

    build("discharge", dis, chg, price)
    build("absorb", absorb, [d or (c and not a) for d, c, a in zip(dis, chg, absorb)], [-p for p in pexp])
    out.sort(key=lambda w: w.start)
    return out


def grid_topup_w(planned_charge_w: float, p_imp: float, stored_value: float, battery: BatterySpec,
                 min_margin: float) -> float:
    """Charge power that may come from the grid in an absorb quarter: the planned charge, if a
    grid kWh is worth storing (p_imp < stored_value x eta_rt - min_margin), else 0."""
    if planned_charge_w <= _W or p_imp >= stored_value * battery.eta_rt - min_margin:
        return 0.0
    return min(planned_charge_w, battery.max_charge_w)


def dispatch_for(plan: Plan, wins: Sequence[Window], index: int, battery: BatterySpec,
                 intervals: Optional[Sequence[Interval]] = None, min_margin: float = 0.0) -> Dispatch:
    """Executor instruction for quarter `index` of the plan.

    With `intervals`, an idle quarter becomes an *opportunistic absorb*: if PV surplus shows up
    that the forecast missed, store it when a stored kWh is worth more than exporting it
    (p_exp < stored_value x eta_rt). Without surplus nothing happens; it never charges from
    the grid. Capacity is kept free when negative export prices lie ahead in the plan.
    """
    q = plan.quarters[index]
    for w in wins:
        if w.contains(q.start):
            if w.kind == "discharge":
                iv = next((i for i in intervals or [] if i.start == q.start), None)
                f = 1.0 if iv is None else export_bias_factor(
                    iv.p_imp, iv.p_exp, q.stored_value_eur_per_kwh * battery.eta_d)
                return Dispatch(Mode.DISCHARGE, True, battery.max_discharge_w, w.limit_kwh, w, bias_factor=f)
            iv = next((i for i in intervals or [] if i.start == q.start), None)
            topup = 0.0 if iv is None else grid_topup_w(-q.power_w, iv.p_imp, q.stored_value_eur_per_kwh,
                                                        battery, min_margin)
            return Dispatch(Mode.ABSORB_PV, True, -battery.max_charge_w, w.limit_kwh, w, min_charge_w=topup)
    if q.power_w < -_W:
        return Dispatch(Mode.CHARGE_GRID, False, q.power_w, q.soc_end_kwh)
    if q.power_w > _W:  # discharge outside a window cannot happen, keep it safe anyway
        return Dispatch(q.mode, True, q.power_w, q.soc_end_kwh)
    if intervals is not None:
        iv = next((i for i in intervals if i.start == q.start), None)
        if iv is not None:
            worth = q.stored_value_eur_per_kwh * battery.eta_rt
            calc = (f"stored value {q.stored_value_eur_per_kwh * 100:.1f} ct x eta {battery.eta_rt:.2f}"
                    f" = {worth * 100:.1f} ct")
            if iv.p_exp < worth:
                neg_ahead = any(i.p_exp < 0 for i in intervals if i.start > q.start)
                ceiling = q.soc_end_kwh if neg_ahead else battery.e_max
                note = f"If there is PV surplus, it is stored: export {iv.p_exp * 100:.1f} ct < {calc}"
                if neg_ahead:
                    note += f", only up to {ceiling:.2f} kWh (negative export prices ahead)"
                return Dispatch(Mode.IDLE, True, -battery.max_charge_w, ceiling, note=note)
            return Dispatch(Mode.IDLE, False, 0.0, None,
                            note=f"If there is PV surplus, it is exported: export {iv.p_exp * 100:.1f} ct >= {calc}")
    return Dispatch(Mode.IDLE, False, 0.0, None)


def execute_quarter(d: Dispatch, net_load_kwh: float, soc_kwh: float,
                    battery: BatterySpec) -> Tuple[float, float]:
    """Quarter-level simulation of the executor: returns (ac_in, ac_out) in kWh.

    net_load_kwh is the *actual* household net load (load - PV) of the quarter.
    Follow mode never exports battery energy; it charges from the grid only up to
    `min_charge_w` in an absorb quarter (top-up, see module docstring).
    """
    b = battery
    room_dc = max(b.e_max - soc_kwh, 0.0)
    avail_dc = max(soc_kwh - b.e_min, 0.0)
    if d.follow and d.power_w > 0:
        floor = b.e_min if d.limit_kwh is None else max(d.limit_kwh, b.e_min)
        cap = min(d.power_w, b.max_discharge_w) / 1000 * QUARTER_H
        return 0.0, max(min(cap, max(net_load_kwh, 0.0), max(soc_kwh - floor, 0.0) * b.eta_d), 0.0)
    if d.follow and d.power_w < 0:
        ceil = b.e_max if d.limit_kwh is None else min(d.limit_kwh, b.e_max)
        cap = min(-d.power_w, b.max_charge_w) / 1000 * QUARTER_H
        want = max(max(-net_load_kwh, 0.0), min(d.min_charge_w, b.max_charge_w) / 1000 * QUARTER_H)
        return max(min(cap, want, max(ceil - soc_kwh, 0.0) / b.eta_c), 0.0), 0.0
    if d.power_w > 0:
        return 0.0, min(d.power_w / 1000 * QUARTER_H, avail_dc * b.eta_d)
    if d.power_w < 0:
        return min(-d.power_w / 1000 * QUARTER_H, room_dc / b.eta_c), 0.0
    return 0.0, 0.0


def execute_fixed(power_w: float, soc_kwh: float, battery: BatterySpec) -> Tuple[float, float]:
    """The plan's power as a fixed setpoint, only clamped by SOC limits."""
    return execute_quarter(Dispatch(Mode.IDLE, False, power_w, None), 0.0, soc_kwh, battery)
