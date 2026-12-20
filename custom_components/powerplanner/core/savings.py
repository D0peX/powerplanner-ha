"""Realised costs and savings per quarter and per day (CLAUDE.md section 6: savings sensors).

Pure Python. Inputs are the quarter log (core/shadow.py): prices, the grid meter's import and
export registers and the battery's charge/discharge counters per quarter.

Per quarter:
    actual    = p_imp x grid_import - p_exp x grid_export              (what the meter billed)
    net load  = grid_import - grid_export + discharged - charged        (household load - PV, AC)
    baseline  = p_imp x max(net, 0) - p_exp x max(-net, 0)              (same household, no battery)
    saving    = baseline - actual - wear x discharged

The baseline nets import and export within a quarter while the actual cost uses the separate
registers; under netting (2026, p_exp = p_imp) this makes no difference, from 2027 it slightly
favours the baseline (savings understated, never overstated).

Inventory accounting (`Inventory`, booked per quarter by the quarter log): charging adds what the
energy cost to a pool (import price, or the export price when the house had a surplus, i.e. PV),
and every DC kWh that leaves the battery (discharge, conversion losses, standby drain) is expensed
at the pool's average cost. The day's `saving_eur` then counts energy bought for later on the day
it is used: saving = baseline - actual - wear + charge cost - cost of energy used. Over a long
period it equals the cash saving minus the change in the stored energy's cost; `cash_saving_eur`
keeps the plain cash view. Found live (11 Dec 2026): 2 kWh bought at 30 ct on Friday and used on
Saturday showed as -EUR 0.30 on Friday.

Per day the SOC change is valued separately (a day that ends with a full battery is not a loss):
    adjusted = saving + (soc_end - soc_start) x value
with `value` the planner's terminal value per stored (DC) kWh for that day. The hindsight
optimum runs the same planner over the realised day (prices and net load known, min_margin 0,
same start SOC) and is SOC-adjusted with the same value; `score_pct` = adjusted / hindsight.
The hindsight model uses the configured efficiency, so a real battery that does better than
that setting can score above 100 %.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, List, Optional, Sequence, Tuple

from .models import BatterySpec, Interval, PlannerConfig
from .planner import plan

QUARTER = timedelta(minutes=15)
FULL_SAMPLE_S = 0.9 * 900  # P1-sample fallback only for quarters that were almost fully sampled


REANCHOR_KWH = 0.5  # stored energy jumped by more than this (restart, SOC reset): start the pool again


@dataclass
class Inventory:
    """Cost of the energy in the battery, followed on the measured SOC (DC kWh)."""

    pool_eur: Optional[float] = None
    energy_kwh: Optional[float] = None

    def book(self, charged_kwh: float, charge_price: float, soc_start_kwh: Optional[float],
             soc_end_kwh: Optional[float], eta_c: float,
             credit_anchor: bool = False) -> Tuple[Optional[float], Optional[float]]:
        """One quarter: (cost of the energy charged, cost of the stored energy that left), EUR.

        Invariant: the sum of (charged - left) over all booked quarters equals the pool, so the
        inventory view never counts a cost twice or loses one.

        - First quarter (no pool yet): what is already stored is valued as if charged now
          (charge price / eta_c per stored kWh). `credit_anchor`: that energy was bought in quarters
          already counted on the cash basis (upgrade from a version without inventory), so its value
          is booked as charged now, else it would be expensed a second time when used (found live
          13-14 Dec 2026: EUR 0.70). Without earlier records (new install) it is not credited: its
          cost was never counted, so expensing it when used is the only place it shows.
        - Unknown SOC: nothing booked, the pool is kept.
        - Stored energy differs from the pool's by more than REANCHOR_KWH at the start of a quarter
          (energy moved while untracked): a loss is written off at the average cost, a gain is added
          at the current price without credit (its charging was not counted either).
        """
        if soc_start_kwh is None or soc_end_kwh is None:
            return None, None
        soc0 = max(soc_start_kwh, 0.0)
        added = charged_kwh * charge_price
        written_off = 0.0
        if self.pool_eur is None or self.energy_kwh is None:
            self.pool_eur = soc0 * charge_price / eta_c  # as if charged now
            if credit_anchor:
                added += self.pool_eur
        elif abs(self.energy_kwh - soc0) > REANCHOR_KWH:
            avg = self.pool_eur / self.energy_kwh if self.energy_kwh > 1e-6 else charge_price / eta_c
            if soc0 < self.energy_kwh:
                written_off = (self.energy_kwh - soc0) * avg
                self.pool_eur = soc0 * avg
            else:
                self.pool_eur += (soc0 - self.energy_kwh) * charge_price / eta_c
        e_in = soc0 + charged_kwh * eta_c
        charged_cost = charged_kwh * charge_price
        cost_per_kwh = (self.pool_eur + charged_cost) / e_in if e_in > 1e-6 else charge_price
        used = max(e_in - soc_end_kwh, 0.0)
        cogs = cost_per_kwh * used
        self.pool_eur = self.pool_eur + charged_cost - cogs
        self.energy_kwh = soc_end_kwh
        return added, cogs + written_off

    def to_dict(self) -> dict:
        return {"pool_eur": self.pool_eur, "energy_kwh": self.energy_kwh}


@dataclass(frozen=True)
class QuarterMoney:
    start: datetime
    p_imp: float
    p_exp: float
    grid_import_kwh: float
    grid_export_kwh: float
    charged_kwh: float
    discharged_kwh: float
    soc_start_kwh: Optional[float]
    source: str  # "registers" | "p1 samples"
    charge_cost_eur: Optional[float] = None  # inventory: cost of the energy charged
    cogs_eur: Optional[float] = None         # inventory: cost of the stored energy that left

    @property
    def net_load_kwh(self) -> float:
        return self.grid_import_kwh - self.grid_export_kwh + self.discharged_kwh - self.charged_kwh

    @property
    def actual_eur(self) -> float:
        return self.p_imp * self.grid_import_kwh - self.p_exp * self.grid_export_kwh

    @property
    def baseline_eur(self) -> float:
        n = self.net_load_kwh
        return self.p_imp * max(n, 0.0) - self.p_exp * max(-n, 0.0)

    @property
    def charge_price(self) -> float:
        """Price of the charged energy: export price when the house had a surplus (PV), else import."""
        return self.p_exp if self.net_load_kwh < 0 else self.p_imp


def quarter_money(entry) -> Optional[QuarterMoney]:
    """One closed quarter from a ShadowEntry, or None without enough measured data."""
    if entry.actual_charge_kwh is None or entry.actual_discharge_kwh is None:
        return None
    p_exp = entry.price_exp if entry.price_exp is not None else entry.price_imp
    if entry.grid_import_kwh is not None and entry.grid_export_kwh is not None:
        imp, exp, src = entry.grid_import_kwh, entry.grid_export_kwh, "registers"
    elif entry.grid_kwh is not None and entry.grid_s >= FULL_SAMPLE_S:
        g = entry.grid_kwh * 900 / entry.grid_s  # scale the sampled part to the whole quarter
        imp, exp, src = max(g, 0.0), max(-g, 0.0), "p1 samples"
    else:
        return None
    return QuarterMoney(datetime.fromisoformat(entry.start), entry.price_imp, p_exp, imp, exp,
                        entry.actual_charge_kwh, entry.actual_discharge_kwh, entry.soc_kwh, src,
                        getattr(entry, "charge_cost_eur", None), getattr(entry, "cogs_eur", None))


def _expected_quarters(start: datetime, end: datetime) -> int:
    return int(round((end - start).total_seconds() / 900))


def day_summary(entries: Sequence, start: datetime, end: datetime, wear_eur_per_kwh: float,
                battery: Optional[BatterySpec] = None, soc_end_kwh: Optional[float] = None) -> dict:
    """Money for quarters in [start, end) (a local day: 92, 96 or 100 quarters).

    entries: ShadowEntry objects (any order, may contain other days). soc_end_kwh: SOC at `end`
    if known (else the last quarter's start SOC is used). battery: enables the hindsight optimum.
    """
    rows = sorted((e for e in entries if start <= datetime.fromisoformat(e.start) < end),
                  key=lambda e: e.start)
    qm = [m for m in (quarter_money(e) for e in rows) if m is not None]
    expected = _expected_quarters(start, end)
    base = sum(m.baseline_eur for m in qm)
    act = sum(m.actual_eur for m in qm)
    ch = sum(m.charged_kwh for m in qm)
    dis = sum(m.discharged_kwh for m in qm)
    wear = wear_eur_per_kwh * dis
    cash = base - act - wear
    # Inventory view where booked, cash view for quarters without (older logs, unknown SOC).
    deferred = sum((m.charge_cost_eur - m.cogs_eur) for m in qm
                   if m.charge_cost_eur is not None and m.cogs_eur is not None)
    booked = sum(1 for m in qm if m.charge_cost_eur is not None and m.cogs_eur is not None)
    saving = cash + deferred
    socs = [m.soc_start_kwh for m in qm if m.soc_start_kwh is not None]
    soc0 = socs[0] if socs else None
    soc1 = soc_end_kwh if soc_end_kwh is not None else (socs[-1] if socs else None)
    out = {
        "date": start.date().isoformat(),
        "quarters": len(qm),
        "missing": max(expected - len(qm), 0),
        "baseline_eur": round(base, 3),
        "actual_eur": round(act, 3),
        "wear_eur": round(wear, 3),
        "saving_eur": round(saving, 3),
        "cash_saving_eur": round(cash, 3),
        "inventory_quarters": booked,
        "charged_kwh": round(ch, 3),
        "discharged_kwh": round(dis, 3),
        "avg_charge_ct": round(sum(m.charge_price * m.charged_kwh for m in qm) / ch * 100, 1) if ch > 0.01 else None,
        "avg_discharge_ct": round(sum(m.p_imp * m.discharged_kwh for m in qm) / dis * 100, 1) if dis > 0.01 else None,
        "soc_start_kwh": None if soc0 is None else round(soc0, 3),
        "soc_end_kwh": None if soc1 is None else round(soc1, 3),
        "p1_sample_quarters": sum(1 for m in qm if m.source == "p1 samples"),
        "value_ct": None, "saving_adjusted_eur": None, "hindsight_eur": None, "score_pct": None,
    }
    complete = len(qm) == expected and all(b.start - a.start == QUARTER for a, b in zip(qm, qm[1:]))
    if battery is None or soc0 is None or soc1 is None or not complete:
        return out
    ivs = [Interval(m.start, m.p_imp, m.p_exp, load_kwh=max(m.net_load_kwh, 0.0),
                    pv_kwh=max(-m.net_load_kwh, 0.0)) for m in qm]
    best = plan(ivs, battery, soc0, PlannerConfig(min_margin_eur_per_kwh=0.0))
    value = best.terminal_value_eur_per_kwh * battery.eta_d  # per stored (DC) kWh, as in the DP
    adj = cash + (soc1 - soc0) * value  # hindsight comparison stays on the cash + SOC basis
    hind = best.savings_eur + (best.quarters[-1].soc_end_kwh - soc0) * value
    out.update({
        "value_ct": round(value * 100, 1),
        "saving_adjusted_eur": round(adj, 3),
        "hindsight_eur": round(hind, 3),
        "score_pct": round(adj / hind * 100) if hind > 0.05 else None,
    })
    return out


def merge_days(stored: Iterable[dict], fresh: Iterable[dict], keep: int = 400) -> List[dict]:
    """Day summaries by date; a fresh summary replaces a stored one only if it has more data."""
    by_date = {d["date"]: d for d in stored}
    for d in fresh:
        old = by_date.get(d["date"])
        if old is None or d["quarters"] >= old["quarters"]:
            by_date[d["date"]] = d
    return [by_date[k] for k in sorted(by_date)][-keep:]
