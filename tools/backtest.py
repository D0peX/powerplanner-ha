"""Replay a quarter CSV (CLAUDE.md section 8b) through the planner.

Compares three cases over the same quarters:
  - no battery: household net load straight from the grid
  - recorded: what the installed battery/EMS actually did (from the CSV)
  - powerplanner: rolling re-plan every quarter with only the prices that were published at
    that moment (tomorrow until 24:00 becomes known at --publish-hour, default 15:00 local)

MVP limitation: load and PV are known perfectly (oracle), so the powerplanner result is an
upper bound for the price logic, not a forecast-quality result.

Usage:
  python -m tools.backtest QUARTERS.csv [--wear 0.056] [--eta 0.83] [--start-soc 0.5] ...
"""

from __future__ import annotations

import argparse
import csv
import math
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional, Sequence
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "powerplanner"))

from core.dispatch import dispatch_for, execute_fixed, execute_quarter, windows  # noqa: E402
from core.economics import StoredCostTracker  # noqa: E402
from core.forecast import build_load_profile  # noqa: E402
from core.temperature import fit_degree_days, hdd  # noqa: E402
from core.models import QUARTER, BatterySpec, Interval, PlannerConfig  # noqa: E402
from core.planner import plan  # noqa: E402
from core.tariff import NL_2026, NL_2027, TariffPeriod, TariffProfile  # noqa: E402

TZ = ZoneInfo("Europe/Amsterdam")


@dataclass
class Row:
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


def read_rows(path: str, export_price: Optional[float], scenario: str = "asis",
              export_vat: bool = True, export_fee: float = 0.0) -> List[Row]:
    """Read quarter rows. scenario:
    asis    p_exp from the CSV, else = p_imp (saldering, 2026)
    nl2027  recover the market price from the all-in 2026 import price (NL_2026 components),
            keep p_imp, set p_exp = market export price under NL_2027 (no netting)
    """
    src = TariffProfile([NL_2026])
    dst = TariffProfile([TariffPeriod(NL_2026.valid_from, NL_2027.energy_tax, NL_2027.purchase_fee,
                                      NL_2027.vat, False, export_fee, export_vat)])
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            if r["p_imp_eur_kwh"] in ("", "None"):
                continue
            p_imp = float(r["p_imp_eur_kwh"])
            ts = datetime.fromisoformat(r["ts"])
            if scenario == "nl2027":
                m = src.market_from_import(p_imp, ts)
                p_imp, p_exp = dst.import_price(m, ts), dst.export_price(m, ts)
            elif export_price is not None:
                p_exp = export_price
            elif r.get("p_exp_eur_kwh"):
                p_exp = float(r["p_exp_eur_kwh"])
            else:
                p_exp = p_imp  # saldering (until end 2026)
            rows.append(Row(ts, p_imp, p_exp,
                            float(r["grid_import_kwh"]), float(r["grid_export_kwh"]),
                            float(r["pv_kwh"]) if r.get("pv_kwh") else None,
                            float(r["batt_charge_kwh"]), float(r["batt_discharge_kwh"]),
                            float(r["soc_pct"]) if r.get("soc_pct") not in (None, "", "None") else None))
    return rows


def known_until(now: datetime, publish_hour: int) -> datetime:
    """End of the last published price day at time `now` (day-ahead publication)."""
    local = now.astimezone(TZ)
    days = 2 if local.hour >= publish_hour else 1
    d = local.date() + timedelta(days=days)  # date arithmetic keeps DST days correct
    end_local = datetime(d.year, d.month, d.day, tzinfo=TZ)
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

    def __init__(self, rows: List[Row], days: int = 7, temp: Optional[dict] = None):
        self.hourly = hourly_net_load(rows)
        self.days = days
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
        key = (now.astimezone(TZ).date(), now.astimezone(TZ).hour // 6)  # refresh every 6 h, like live
        if key != self._key:
            lo = now - timedelta(days=self.days)
            self._profile = build_load_profile([(t, v) for t, v in self.hourly if lo <= t < now - timedelta(hours=1)], TZ)
            self._key = key
            if self.temp:
                self._refit(now)
        return self._profile

    def _refit(self, now: datetime) -> None:
        today = now.astimezone(TZ).date()
        load_d: dict = defaultdict(float)
        hdd_d: dict = defaultdict(list)
        for t, v in self.hourly:
            d = t.astimezone(TZ).date()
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
        n = prof.quarter_kwh(r.ts, TZ, self.fallback) if prof else self.fallback
        t_h = self.temp.get(r.ts.replace(minute=0))
        if self._fit is not None and t_h is not None:
            n += self._fit.hourly_correction_kwh(hdd(t_h), self._hdd_ref) / 4
            self.corrected += 1
        return Interval(r.ts, r.p_imp, r.p_exp, load_kwh=max(n, 0.0), pv_kwh=0.0)


def run(rows: List[Row], bat: BatterySpec, cfg: PlannerConfig, start_soc: Optional[float],
        publish_hour: int, out_csv: Optional[str] = None, replan_every: int = 1,
        load: str = "oracle", execution: str = "fixed", tol: float = 0.01,
        temp: Optional[dict] = None, standby_w: float = 0.0) -> dict:
    """load: oracle (perfect net-load foresight) | forecast (7-day median per hour, like live).
    execution: fixed (plan power as setpoint) | follow (windows + budget, follow the real load).
    standby_w: physical self-consumption of the simulated battery (from the SOC above the floor,
    from the grid at the floor). Whether the planner knows it is bat.standby_w."""
    if start_soc is None and rows[0].soc_pct is not None:
        soc = bat.capacity_kwh * rows[0].soc_pct / 100.0  # same start as the real battery
    else:
        soc = bat.e_min + (0.5 if start_soc is None else start_soc) * bat.usable_kwh
    soc = min(max(soc, bat.e_min), bat.e_max)
    soc0 = soc
    group = "day" if (rows[-1].ts - rows[0].ts).days <= 62 else "month"
    daily: dict = defaultdict(lambda: [0.0, 0.0, 0.0])  # baseline, recorded, powerplanner (incl. wear)
    tracker = StoredCostTracker.with_initial(bat.eta_rt, soc - bat.e_min, sum(r.p_imp for r in rows) / len(rows))
    fc = Forecaster(rows, temp=temp) if load == "forecast" else None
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
        contiguous = i > 0 and r.ts - rows[i - 1].ts == QUARTER
        if p is None or pos >= min(replan_every, len(p.quarters)) or not contiguous:
            until = known_until(r.ts, publish_hour)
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
            d = dispatch_for(p, wins, pos, bat, plan_horizon)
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
        d_ = daily[r.ts.astimezone(TZ).date() if group == "day" else r.ts.astimezone(TZ).strftime("%Y-%m")]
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
        log.append({"ts": r.ts.isoformat(), "p_imp": r.p_imp, "net_load_kwh": round(r.net_load, 4),
                    "mode": mode, "power_w": round((ac_out - ac_in) * 4000), "plan_w": round(q.power_w),
                    "soc_kwh": round(soc, 3),
                    "reason": q.reason, "stored_value_ct": round(q.stored_value_eur_per_kwh * 100, 2),
                    "stored_cost_ct": round(tracker.eur_per_deliverable_kwh * 100, 2),
                    "horizon_q": len(p.quarters), "explanation": q.explanation})
    if out_csv:
        with open(out_csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(log[0]))
            w.writeheader()
            w.writerows(log)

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
        grid_to_batt_unplanned=grid_to_batt_unplanned, switches=switches, load=load, execution=execution, tol=tol, soc_known=soc_known, start_soc_kwh=soc0,
        implied_eta=implied_eta_rt(rec_ch, rec_dis, rec_dsoc) if soc_known else None,
        daily=dict(daily), group=group,
    )


def report(res: dict, bat: BatterySpec, cfg: PlannerConfig) -> str:
    val = res["mean_price"] * bat.eta_d  # neutral value of 1 DC kWh left in the battery

    def block(name, cost, wear, dsoc, ch, dis, extra=""):
        gain = res["baseline"] - cost - wear
        adj = gain + dsoc * val
        return (f"{name:<14} grid EUR {cost:7.2f}  wear EUR {wear:5.2f}  gain vs no battery EUR {gain:6.2f}"
                f"  (SOC change {dsoc:+.2f} kWh -> adjusted EUR {adj:6.2f})\n"
                f"{'':<14} charged {ch:5.2f} kWh, discharged {dis:5.2f} kWh, "
                f"~{dis / (bat.usable_kwh * bat.eta_d):.1f} cycles{extra}")

    days = (res["end"] - res["start"]).total_seconds() / 86400 + 0.25 / 24
    lines = [
        f"Backtest {res['start']:%Y-%m-%d %H:%M} .. {res['end']:%Y-%m-%d %H:%M} UTC, "
        f"{res['quarters']} quarters ({days:.1f} days), mean import price {res['mean_price'] * 100:.1f} ct",
        f"Params: eta_rt {bat.eta_rt}, wear {bat.wear_eur_per_kwh * 100:.1f} ct/kWh, "
        f"min_margin {cfg.min_margin_eur_per_kwh * 100:.1f} ct, "
        f"limits {bat.max_charge_w:.0f}/{bat.max_discharge_w:.0f} W, usable {bat.usable_kwh:.2f} kWh",
        "",
        f"{'no battery':<14} grid EUR {res['baseline']:7.2f}",
        block("recorded", res["rec_cost"], res["rec_wear"], res["rec_dsoc"], res["rec_ch"], res["rec_dis"],
              f"; avg charge {res['rec_avg_ch'] * 100:.1f} ct, avg discharge {res['rec_avg_dis'] * 100:.1f} ct, "
              f"{res['rec_both']} quarters with charge+discharge"),
        block("powerplanner", res["sim_cost"], res["sim_wear"], res["sim_dsoc"], res["sim_ch"], res["sim_dis"],
              f"; stored_cost at end {res['stored_cost'] * 100:.1f} ct/kWh\n"
              f"{'':<14} load {res['load']}, execution {res['execution']}"
              + (f" (window tol {res['tol'] * 100:.1f} ct)" if res['execution'] == 'follow' else "")
              + f": battery->grid {res['batt_to_grid']:.2f} kWh, grid->battery in PV mode "
              f"{res['grid_to_batt_unplanned']:.2f} kWh, {res['switches']} switches\n"
              f"{'':<14} grid export {res['exp_total']:.1f} kWh, of which absorbable inside a discharge "
              f"window {res['exp_in_dis_win']:.2f} kWh (worth up to EUR {res['exp_in_dis_win_val']:.2f})"
              + (f"\n{'':<14} standby {res['standby_w']:.1f} W (planner {'knows' if bat.standby_w else 'ignores'}"
                 f" it): {res['standby_kwh']:.1f} kWh, of which {res['standby_grid_kwh']:.1f} kWh from the grid "
                 f"at the floor" if res['standby_w'] else "")),
    ]
    if res["implied_eta"]:
        lines.append(f"{'':<14} implied round-trip efficiency from energy and SOC: {res['implied_eta']:.3f} "
                     f"(set {bat.eta_rt}; SOC is 1 % = {bat.capacity_kwh / 100:.2f} kWh resolution)")
    lines += ["", f"Per {res['group']} (local), gain vs no battery incl. wear, not SOC-adjusted:",
              f"  {'date':<10} {'baseline':>9} {'recorded':>9} {'powerplanner':>13}"]
    for day, (b, r, s) in sorted(res["daily"].items()):
        lines.append(f"  {day} {b:9.2f} {b - r:9.2f} {b - s:13.2f}")
    soc_note = ("Recorded SOC change from SOC data; powerplanner starts at the recorded SOC."
                if res["soc_known"] else
                f"Recorded SOC change implied at eta_rt {bat.eta_rt} (no SOC in data).")
    lines += [
        "",
        ("Caveats: powerplanner uses perfect net-load foresight (oracle). " if res["load"] == "oracle" else
         "Load: planned on a 7-day median forecast, executed against the real load. ") + soc_note,
        "Adjusted = gain + SOC change valued at mean price x eta_d. Import/export within a quarter are",
        "netted for no-battery and powerplanner, not for recorded (real registers). Hourly-statistics",
        "periods net battery charge/discharge within each hour.",
    ]
    return "\n".join(lines)


def read_temp(path: str) -> dict:
    """Hourly outdoor temperature keyed by UTC hour start."""
    out = {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            v = r.get("mean")
            if v in (None, "", "None"):
                continue
            if r.get("start_utc_ms"):
                ts = datetime.fromtimestamp(int(r["start_utc_ms"]) / 1000, timezone.utc)
            else:
                ts = datetime.fromisoformat(r["ts"]).astimezone(timezone.utc)
            out[ts.replace(minute=0, second=0, microsecond=0)] = float(v)
    return out


def main(argv: Optional[Sequence[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input")
    ap.add_argument("--capacity", type=float, default=5.12)
    ap.add_argument("--min-soc", type=float, default=0.12)
    ap.add_argument("--max-soc", type=float, default=1.0)
    ap.add_argument("--max-charge-w", type=float, default=1500)
    ap.add_argument("--max-discharge-w", type=float, default=1000)
    ap.add_argument("--eta", type=float, default=0.83, help="round-trip efficiency")
    ap.add_argument("--wear", type=float, default=0.0397,
                    help="EUR per AC kWh discharged (default: reference battery, EUR 1000 / "
                         "(6000 cycles x 5.12 kWh x 0.9 DoD x eta_d))")
    ap.add_argument("--min-margin", type=float, default=0.03)
    ap.add_argument("--start-soc", type=float,
                    help="fraction of usable energy at start (default: recorded SOC, else 0.5)")
    ap.add_argument("--export-price", type=float, help="fixed export price EUR/kWh (default: = import)")
    ap.add_argument("--publish-hour", type=int, default=15,
                    help="local hour from which tomorrow (until 24:00) is known; EPEX: 15")
    ap.add_argument("--out", help="per-quarter decision log CSV")
    ap.add_argument("--scenario", choices=["asis", "nl2027"], default="asis",
                    help="asis: prices as in CSV (2026 saldering); nl2027: same market prices, no netting")
    ap.add_argument("--no-export-vat", action="store_true", help="nl2027: export credit without VAT")
    ap.add_argument("--export-fee", type=float, default=0.0, help="nl2027: feed-in cost EUR/kWh excl. VAT")
    ap.add_argument("--replan-every", type=int, default=1, help="re-plan every N quarters (4 for hourly data)")
    ap.add_argument("--load", choices=["oracle", "forecast"], default="oracle",
                    help="oracle: perfect net-load foresight; forecast: 7-day median per hour, like live")
    ap.add_argument("--execution", choices=["fixed", "follow"], default="fixed",
                    help="fixed: plan power as setpoint; follow: windows + budget, follow the real load")
    ap.add_argument("--tol", type=float, default=0.01, help="window price tolerance EUR/kWh (follow)")
    ap.add_argument("--standby-w", type=float, default=0.0,
                    help="simulated battery self-consumption W (reference install: ~7.2)")
    ap.add_argument("--plan-standby", action="store_true", help="planner knows --standby-w")
    ap.add_argument("--temp", help="CSV with hourly outdoor temperature (start_utc_ms or ts, mean): "
                    "degree-day correction of the load forecast")
    a = ap.parse_args(argv)
    bat = BatterySpec(a.capacity, a.min_soc, a.max_soc, a.max_charge_w, a.max_discharge_w, a.eta, a.wear,
                      standby_w=a.standby_w if a.plan_standby else 0.0)
    cfg = PlannerConfig(min_margin_eur_per_kwh=a.min_margin)
    rows = read_rows(a.input, a.export_price, a.scenario, not a.no_export_vat, a.export_fee)
    print(f"Scenario: {a.scenario}" + (f" (export VAT {'off' if a.no_export_vat else 'on'}, "
                                        f"fee {a.export_fee * 100:.1f} ct)" if a.scenario == "nl2027" else ""))
    print(report(run(rows, bat, cfg, a.start_soc, a.publish_hour, a.out, a.replan_every,
                     a.load, a.execution, a.tol, read_temp(a.temp) if a.temp else None,
                     a.standby_w), bat, cfg))


if __name__ == "__main__":
    main()
