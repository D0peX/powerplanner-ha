"""Replay history through the planner with a simulated battery (backtest and battery sizing).

Pure Python, no I/O: `tools/backtest.py` reads CSV files and prints the report, the HA layer
reads recorder statistics (sizing mode). Both use `run()`, so their numbers cannot drift apart.

For every quarter the planner sees only what was known at that moment: prices published until
the end of the day (tomorrow from `publish_hour`), and either the real net load (oracle) or a
7-day median forecast. Execution either applies the plan's power (fixed) or follows the real
load inside the plan's windows like the live LoadFollower (follow).
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, List, Optional
from zoneinfo import ZoneInfo

from .dispatch import dispatch_for, execute_fixed, execute_quarter, windows
from .economics import StoredCostTracker
from .forecast import ProfileMethod, build_load_profile
from .models import QUARTER, BatterySpec, Interval, PlannerConfig
from .planner import plan
from .temperature import fit_degree_days, hdd

DEFAULT_TZ = ZoneInfo("Europe/Amsterdam")


@dataclass
class Row:
    """One measured quarter: prices and the grid/battery energy that really flowed (kWh)."""

    ts: datetime
    p_imp: float
    p_exp: float
    imp: float
    exp: float
    pv: Optional[float]
    ch: float
    dis: float
    soc_pct: Optional[float] = None

    @property
    def net_load(self) -> float:
        """Household load minus PV (kWh): P1 + P_batt, i.e. what the grid sees without battery."""
        return self.imp - self.exp + self.dis - self.ch


def known_until(now: datetime, publish_hour: int, tz: ZoneInfo = DEFAULT_TZ) -> datetime:
    """End of the last published price day at time `now` (day-ahead publication)."""
    local = now.astimezone(tz)
    days = 2 if local.hour >= publish_hour else 1
    d = local.date() + timedelta(days=days)  # date arithmetic keeps DST days correct
    end_local = datetime(d.year, d.month, d.day, tzinfo=tz)
    return end_local.astimezone(now.tzinfo)


def interval(r: Row) -> Interval:
    n = r.net_load
    return Interval(r.ts, r.p_imp, r.p_exp, load_kwh=max(n, 0.0), pv_kwh=max(-n, 0.0))


def grid_cost(p_imp: float, p_exp: float, grid: float) -> float:
    return p_imp * max(grid, 0.0) - p_exp * max(-grid, 0.0)


def implied_eta_rt(ch: float, dis: float, dsoc_dc: float) -> Optional[float]:
    """Solve ch*e - dis/e = dsoc for e = eta_c = eta_d; return e^2 (round trip)."""
    if ch <= 0:
        return None
    e = (dsoc_dc + math.sqrt(dsoc_dc ** 2 + 4 * ch * dis)) / (2 * ch)
    return e * e


def hourly_net_load(rows: List[Row]) -> List[tuple]:
    """Actual net load per UTC hour (kWh), for the rolling load forecast."""
    acc: dict = defaultdict(float)
    for r in rows:
        acc[r.ts.replace(minute=0)] += r.net_load
    return sorted(acc.items())


class Forecaster:
    """Live-like net-load forecast: median per local hour over the previous `days` days."""

    def __init__(self, rows: List[Row], days: int = 7, temp: Optional[dict] = None,
                 tz: ZoneInfo = DEFAULT_TZ, method: Optional[ProfileMethod] = None):
        self.hourly = hourly_net_load(rows)
        self.method = method or ProfileMethod(days=days)
        self.days = self.method.days
        self.tz = tz
        self.fallback = sum(r.net_load for r in rows) / len(rows)
        self._key = None
        self._profile = None
        # Optional outdoor temperature per UTC hour (degree-day correction, core/temperature.py).
        # The actual temperature stands in for the weather forecast (oracle temperature).
        self.temp = temp or {}
        self._fit = None
        self._hdd_ref = 0.0
        self.corrected = 0

    def profile(self, now: datetime):
        local = now.astimezone(self.tz)
        key = (local.date(), local.hour // 6)  # refresh every 6 h, like live
        if key != self._key:
            lo = now - timedelta(days=self.days)
            self._profile = build_load_profile(
                [(t, v) for t, v in self.hourly if lo <= t < now - timedelta(hours=1)], self.tz,
                method=self.method)
            self._key = key
            if self.temp:
                self._refit(now)
        return self._profile

    def _refit(self, now: datetime) -> None:
        today = now.astimezone(self.tz).date()
        load_d: dict = defaultdict(float)
        hdd_d: dict = defaultdict(list)
        for t, v in self.hourly:
            d = t.astimezone(self.tz).date()
            if today - timedelta(days=28) <= d < today and t in self.temp:
                load_d[d] += v
                hdd_d[d].append(hdd(self.temp[t]))
        daily = [(d, load_d[d], sum(h) / len(h)) for d, h in hdd_d.items() if len(h) >= 23]
        self._fit = fit_degree_days(daily)
        lo = now - timedelta(days=self.days)
        ref = [hdd(v) for t, v in self.temp.items() if lo <= t < now]
        self._hdd_ref = sum(ref) / len(ref) if ref else 0.0

    def interval(self, r: Row, now: datetime) -> Interval:
        prof = self.profile(now)
        n = prof.quarter_kwh(r.ts, self.tz, self.fallback) if prof else self.fallback
        t_h = self.temp.get(r.ts.replace(minute=0))
        if self._fit is not None and t_h is not None:
            n += self._fit.hourly_correction_kwh(hdd(t_h), self._hdd_ref) / 4
            self.corrected += 1
        # Unclipped profiles can forecast a surplus (typical PV of the past days): give it as PV.
        return Interval(r.ts, r.p_imp, r.p_exp, load_kwh=max(n, 0.0), pv_kwh=max(-n, 0.0))


def run(rows: List[Row], bat: BatterySpec, cfg: PlannerConfig, start_soc: Optional[float],
        publish_hour: int, replan_every: int = 1, load: str = "oracle", execution: str = "fixed",
        tol: float = 0.01, temp: Optional[dict] = None, standby_w: float = 0.0,
        tz: ZoneInfo = DEFAULT_TZ, keep_log: bool = False,
        progress: Optional[Callable[[int, int], None]] = None,
        method: Optional[ProfileMethod] = None, forecaster: Optional["Forecaster"] = None) -> dict:
    """Simulate `bat` over `rows` and return totals (EUR, kWh) for no battery, recorded, simulated.

    load: oracle (perfect net-load foresight) | forecast (7-day median per hour, like live).
    execution: fixed (plan power as setpoint) | follow (windows + budget, follow the real load).
    standby_w: physical self-consumption of the simulated battery (from the SOC above the floor,
    from the grid at the floor). Whether the planner knows it is bat.standby_w.
    start_soc: fraction of usable energy; None = the recorded SOC if known, else 0.5.
    keep_log: add a per-quarter decision log under "log". progress(done, total) is called per day.
    """
    if start_soc is None and rows[0].soc_pct is not None:
        soc = bat.capacity_kwh * rows[0].soc_pct / 100.0  # same start as the real battery
    else:
        soc = bat.e_min + (0.5 if start_soc is None else start_soc) * bat.usable_kwh
    soc = min(max(soc, bat.e_min), bat.e_max)
    soc0 = soc
    group = "day" if (rows[-1].ts - rows[0].ts).days <= 62 else "month"
    daily: dict = defaultdict(lambda: [0.0, 0.0, 0.0])  # baseline, recorded, simulated (incl. wear)
    tracker = StoredCostTracker.with_initial(bat.eta_rt, soc - bat.e_min, sum(r.p_imp for r in rows) / len(rows))
    fc = (forecaster or Forecaster(rows, temp=temp, tz=tz, method=method)) if load == "forecast" else None
    sim_cost = sim_wear = sim_dis = sim_ch = 0.0
    batt_to_grid = grid_to_batt_unplanned = 0.0
    exp_total = exp_in_dis_win = exp_in_dis_win_val = 0.0  # surplus exported, and inside a discharge window
    standby_kwh = standby_grid_kwh = 0.0
    switches = 0
    prev_dir = 0
    log = []
    p = None
    wins: list = []
    pos = 0
    for i, r in enumerate(rows):
        if progress is not None and i % 96 == 0:
            progress(i, len(rows))
        contiguous = i > 0 and r.ts - rows[i - 1].ts == QUARTER
        if p is None or pos >= min(replan_every, len(p.quarters)) or not contiguous:
            until = known_until(r.ts, publish_hour, tz)
            horizon = []
            for j in range(i, len(rows)):  # contiguous quarters only (price gaps split horizons)
                if rows[j].ts >= until or (j > i and rows[j].ts - rows[j - 1].ts != QUARTER):
                    break
                horizon.append(fc.interval(rows[j], r.ts) if fc else interval(rows[j]))
            p, pos = plan(horizon, bat, soc, cfg), 0
            plan_horizon = horizon
            wins = windows(p, horizon, bat, cfg.min_margin_eur_per_kwh, tol) if execution == "follow" else []
        q = p.quarters[pos]
        if execution == "follow":
            d = dispatch_for(p, wins, pos, bat, plan_horizon, cfg.min_margin_eur_per_kwh)
            ac_in, ac_out = execute_quarter(d, r.net_load, soc, bat)
            mode = d.mode.value + ("~" if d.follow else "")
        else:
            ac_in, ac_out = execute_fixed(q.power_w, soc, bat)
            mode = q.mode.value
        pos += 1
        grid = r.net_load + ac_in - ac_out
        batt_to_grid += max(0.0, ac_out - max(r.net_load, 0.0))
        if grid < 0:
            exp_total += -grid
            if execution == "follow" and d.follow and d.power_w > 0:
                # Surplus exported while a discharge window was active: could the battery have
                # absorbed it, and what is that worth (stored value x eta - export price)?
                room_ac = max(bat.e_max - (soc - ac_out / bat.eta_d), 0.0) / bat.eta_c
                cap = bat.max_charge_w / 1000 * 0.25
                kwh = min(-grid, room_ac, cap)
                exp_in_dis_win += kwh
                exp_in_dis_win_val += kwh * max(q.stored_value_eur_per_kwh * bat.eta_rt - r.p_exp, 0.0)
        if q.mode.value == "ABSORB_PV" or (execution == "follow" and d.follow and d.power_w < 0):
            grid_to_batt_unplanned += max(0.0, ac_in - max(-r.net_load, 0.0))
        direction = 1 if ac_out > 0.01 else (-1 if ac_in > 0.01 else 0)
        if direction != 0 and direction != prev_dir:
            switches += 1
        prev_dir = direction
        sim_cost += grid_cost(r.p_imp, r.p_exp, grid)
        sim_wear += bat.wear_eur_per_kwh * ac_out
        d_ = daily[r.ts.astimezone(tz).date() if group == "day" else r.ts.astimezone(tz).strftime("%Y-%m")]
        d_[0] += grid_cost(r.p_imp, r.p_exp, r.net_load)
        d_[1] += r.p_imp * r.imp - r.p_exp * r.exp + bat.wear_eur_per_kwh * r.dis
        d_[2] += grid_cost(r.p_imp, r.p_exp, grid) + bat.wear_eur_per_kwh * ac_out
        sim_dis += ac_out
        sim_ch += ac_in
        pv_part = min(ac_in, max(-r.net_load, 0.0))
        tracker.charge(pv_part, r.p_exp)
        tracker.charge(ac_in - pv_part, r.p_imp)
        tracker.discharge(ac_out)
        soc = min(max(soc + ac_in * bat.eta_c - ac_out / bat.eta_d, bat.e_min), bat.e_max)
        if standby_w > 0:
            drain = standby_w / 1000 * 0.25
            from_batt = min(drain, max(soc - bat.e_min, 0.0))
            soc -= from_batt
            extra = (drain - from_batt) / bat.eta_c  # floor: the device recharges from the grid
            standby_kwh += drain
            standby_grid_kwh += extra
            sim_cost += r.p_imp * extra
            d_[2] += r.p_imp * extra
        if keep_log:
            log.append({"ts": r.ts.isoformat(), "p_imp": r.p_imp, "net_load_kwh": round(r.net_load, 4),
                        "mode": mode, "power_w": round((ac_out - ac_in) * 4000), "plan_w": round(q.power_w),
                        "soc_kwh": round(soc, 3),
                        "reason": q.reason, "stored_value_ct": round(q.stored_value_eur_per_kwh * 100, 2),
                        "stored_cost_ct": round(tracker.eur_per_deliverable_kwh * 100, 2),
                        "horizon_q": len(p.quarters), "explanation": q.explanation})

    base = sum(grid_cost(r.p_imp, r.p_exp, r.net_load) for r in rows)
    rec_cost = sum(r.p_imp * r.imp - r.p_exp * r.exp for r in rows)
    rec_dis = sum(r.dis for r in rows)
    rec_ch = sum(r.ch for r in rows)
    both = sum(1 for r in rows if r.ch > 0.01 and r.dis > 0.01)
    mean_p = sum(r.p_imp for r in rows) / len(rows)
    sim_dsoc = soc - soc0
    soc_known = rows[0].soc_pct is not None and rows[-1].soc_pct is not None
    if soc_known:
        rec_dsoc = (rows[-1].soc_pct - rows[0].soc_pct) / 100.0 * bat.capacity_kwh
    else:
        rec_dsoc = rec_ch * bat.eta_c - rec_dis / bat.eta_d  # implied, assumes eta_rt
    if progress is not None:
        progress(len(rows), len(rows))
    return dict(
        quarters=len(rows), start=rows[0].ts, end=rows[-1].ts, mean_price=mean_p,
        baseline=base,
        rec_cost=rec_cost, rec_wear=bat.wear_eur_per_kwh * rec_dis, rec_ch=rec_ch, rec_dis=rec_dis,
        rec_both=both, rec_dsoc=rec_dsoc,
        rec_avg_ch=(sum(r.ch * r.p_imp for r in rows) / rec_ch) if rec_ch else 0,
        rec_avg_dis=(sum(r.dis * r.p_imp for r in rows) / rec_dis) if rec_dis else 0,
        sim_cost=sim_cost, sim_wear=sim_wear, sim_ch=sim_ch, sim_dis=sim_dis, sim_dsoc=sim_dsoc,
        stored_cost=tracker.eur_per_deliverable_kwh, batt_to_grid=batt_to_grid,
        exp_total=exp_total, exp_in_dis_win=exp_in_dis_win, exp_in_dis_win_val=exp_in_dis_win_val,
        standby_w=standby_w, standby_kwh=standby_kwh, standby_grid_kwh=standby_grid_kwh,
        grid_to_batt_unplanned=grid_to_batt_unplanned, switches=switches, load=load, execution=execution,
        tol=tol, soc_known=soc_known, start_soc_kwh=soc0,
        implied_eta=implied_eta_rt(rec_ch, rec_dis, rec_dsoc) if soc_known else None,
        daily=dict(daily), group=group, log=log,
    )
