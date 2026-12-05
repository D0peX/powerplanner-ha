"""Battery sizing for households without a battery: how many units of a type pay off?

Pure Python. Input is hourly history the household already has (grid import and export per hour
and an all-in import price per hour), e.g. from the Tibber integration's statistics (cost /
consumption) or from P1 counters plus a price sensor's statistics. Each hour is split into four
equal quarters and replayed with `core/simulate.run()` (forecast load, follow execution,
re-plan hourly), for 1..N units, under the 2026 rules (netting) and the 2027 rules (no netting,
export at market price), from the same history.

Hourly data hides what happens within an hour: import and export in the same hour are netted
for the simulated battery, and the price is the hour's (consumption-weighted) average. Results
are per covered day and extrapolated to a year; the months covered are reported, because a
winter-only history says little about summer PV.

Economics per unit count n (all EUR, wear = purchase price spread over the warranty cycles):
    cash per year   = (baseline - simulated cost) x 365 / days        (before wear)
    life (years)    = min(calendar years, warranty cycles / cycles per year)
    lifetime net    = cash per year x life - n x price
    payback (years) = n x price / cash per year
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from .models import BatterySpec, PlannerConfig
from .simulate import DEFAULT_TZ, Row, run
from .tariff import TariffPeriod, TariffProfile

HOUR = timedelta(hours=1)
MAX_PRICE_GAP_H = 3          # an hour without price takes the previous hour's price up to this
MIN_DAYS = 14                # fewer covered days: no result, too little to say anything
MONTH_COVERED = 0.8          # a month counts as covered from this share of its hours


@dataclass(frozen=True)
class BatteryType:
    """One unit as sold. Several units add capacity, power and standby loss."""

    price_eur: float = 1000.0
    capacity_kwh: float = 5.12
    charge_w: float = 1500.0
    discharge_w: float = 1000.0
    cycles: float = 6000.0
    dod: float = 0.9               # usable fraction of capacity
    calendar_years: float = 10.0   # expected life regardless of cycles (warranty years)
    eta_rt: float = 0.87
    standby_w: float = 7.0         # per unit, measured on the reference battery

    @property
    def wear_eur_per_kwh(self) -> float:
        """Purchase price per AC kWh discharged over the warranty cycles (CLAUDE.md section 2)."""
        return self.price_eur / (self.cycles * self.capacity_kwh * self.dod * math.sqrt(self.eta_rt))

    def spec(self, units: int) -> BatterySpec:
        return BatterySpec(self.capacity_kwh * units, 1.0 - self.dod, 1.0, self.charge_w * units,
                           self.discharge_w * units, self.eta_rt, self.wear_eur_per_kwh,
                           standby_w=self.standby_w * units)


def hourly_rows(imp: Dict[datetime, float], exp: Dict[datetime, float],
                price: Dict[datetime, float]) -> Tuple[List[Row], int]:
    """Quarter rows from hourly import/export (kWh) and all-in import price (EUR/kWh), UTC hours.

    An hour needs an import value; export defaults to 0; a missing price takes the previous
    hour's price for up to MAX_PRICE_GAP_H hours, else the hour is skipped (the gap splits the
    planning horizon in the simulation). Returns (rows, hours without a usable price).
    """
    rows: List[Row] = []
    skipped = 0
    last: Optional[Tuple[datetime, float]] = None
    for h in sorted(imp):
        p = price.get(h)
        if p is None and last is not None and h - last[0] <= MAX_PRICE_GAP_H * HOUR:
            p = last[1]
        elif p is not None:
            last = (h, p)
        if p is None:
            skipped += 1
            continue
        i, x = max(imp[h], 0.0) / 4, max(exp.get(h, 0.0), 0.0) / 4
        for k in range(4):
            rows.append(Row(h + k * timedelta(minutes=15), p, p, i, x, None, 0.0, 0.0))
    return rows, skipped


def tibber_hourly(consumption: Dict[datetime, float], cost: Dict[datetime, float],
                  production: Optional[Dict[datetime, float]] = None,
                  profit: Optional[Dict[datetime, float]] = None,
                  min_kwh: float = 0.05) -> Dict[datetime, float]:
    """All-in import price per hour from Tibber statistics.

    Normally cost / consumption. Sunny hours often have (almost) no consumption, only feed-in;
    there the price is profit / production. On the reference install that was the price sensor's
    import price minus the sales fee (2.48 ct incl. VAT in 2026, 0 in Dec 2025), so those hours are
    priced slightly low. Without this fallback they were skipped, and with them most of the
    feed-in (1221 of 1753 kWh in a year), which is exactly what a battery would store.
    """
    out = {h: cost[h] / c for h, c in consumption.items() if c >= min_kwh and h in cost}
    for h, p in (production or {}).items():
        if h not in out and p >= min_kwh and profit and h in profit:
            out[h] = profit[h] / p
    return out


def scenario_rows(rows: List[Row], scenario: str, energy_tax: float, energy_tax_2027: float,
                  purchase_fee: float, vat: float, export_vat: bool = True,
                  export_fee: float = 0.0) -> List[Row]:
    """Prices under a rule set, from the all-in import prices in the history.

    "2026": netting, export worth the import price. "2027": the market price is recovered from
    the all-in price with the 2026 components (energy_tax, purchase_fee, vat) and re-priced with
    the 2027 rules: import with energy_tax_2027, export at market (+VAT if export_vat) - fee.
    History from before 2026 is recovered with the 2026 energy tax too (approximation).
    """
    if scenario == "2026":
        return [replace(r, p_exp=r.p_imp) for r in rows]
    if scenario != "2027":
        raise ValueError(f"unknown scenario {scenario}")
    start = date(2000, 1, 1)
    src = TariffProfile([TariffPeriod(start, energy_tax, purchase_fee, vat, True)])
    dst = TariffProfile([TariffPeriod(start, energy_tax_2027, purchase_fee, vat, False, export_fee, export_vat)])
    out = []
    for r in rows:
        m = src.market_from_import(r.p_imp, r.ts)
        out.append(replace(r, p_imp=dst.import_price(m, r.ts), p_exp=dst.export_price(m, r.ts)))
    return out


def coverage(rows: List[Row], tz: ZoneInfo = DEFAULT_TZ) -> dict:
    """Covered days and the months with at least MONTH_COVERED of their hours."""
    per_month: Dict[str, int] = {}
    for r in rows[::4]:
        key = r.ts.astimezone(tz).strftime("%Y-%m")
        per_month[key] = per_month.get(key, 0) + 1
    months = []
    for key, hours in sorted(per_month.items()):
        y, m = int(key[:4]), int(key[5:])
        nxt = date(y + (m == 12), m % 12 + 1, 1)
        days_in = (nxt - date(y, m, 1)).days
        if hours >= MONTH_COVERED * days_in * 24:
            months.append(key)
    return {"days": round(len(rows) / 96, 1), "months_covered": months,
            "first": rows[0].ts.isoformat() if rows else None,
            "last": rows[-1].ts.isoformat() if rows else None}


def size(rows: List[Row], bt: BatteryType, max_units: int, scenarios=("2026", "2027"),
         tariff: Optional[dict] = None, tz: ZoneInfo = DEFAULT_TZ, publish_hour: int = 15,
         min_margin: float = 0.03,
         progress: Optional[Callable[[str], None]] = None) -> dict:
    """Simulate 1..max_units units under each rule set. rows: from hourly_rows (p_exp unused).

    tariff: energy_tax, energy_tax_2027, purchase_fee, vat, export_vat, export_fee (EUR/kWh, VAT
    fraction); defaults are the NL 2026/2027 values. The SOC grid step grows with the unit count
    so every size costs about the same computing time (0.05 kWh per unit).
    """
    t = {"energy_tax": 0.09161, "energy_tax_2027": 0.0880, "purchase_fee": 0.0205, "vat": 0.21,
         "export_vat": True, "export_fee": 0.0, **(tariff or {})}
    cov = coverage(rows, tz)
    out: dict = {"coverage": cov, "battery": asdict(bt), "wear_ct_per_kwh": round(bt.wear_eur_per_kwh * 100, 2),
                 "scenarios": {}, "recommended_units": {}}
    if cov["days"] < MIN_DAYS:
        out["error"] = f"only {cov['days']} days of usable history, need at least {MIN_DAYS}"
        return out
    days = cov["days"]
    for sc in scenarios:
        sr = scenario_rows(rows, sc, t["energy_tax"], t["energy_tax_2027"], t["purchase_fee"], t["vat"],
                           t["export_vat"], t["export_fee"])
        results = []
        prev_cash = 0.0
        for n in range(1, max_units + 1):
            if progress:
                progress(f"{sc} rules, {n} unit{'s' if n > 1 else ''}")
            spec = bt.spec(n)
            cfg = PlannerConfig(min_margin_eur_per_kwh=min_margin, soc_step_kwh=0.05 * n)
            res = run(sr, spec, cfg, 0.5, publish_hour, replan_every=4, load="forecast",
                      execution="follow", standby_w=bt.standby_w * n, tz=tz)
            cash = (res["baseline"] - res["sim_cost"]) * 365 / days
            wear = res["sim_wear"] * 365 / days
            cycles = res["sim_dis"] / (spec.usable_kwh * spec.eta_d) * 365 / days
            life = min(bt.calendar_years, bt.cycles / cycles) if cycles > 0 else bt.calendar_years
            invest = n * bt.price_eur
            results.append({
                "units": n, "capacity_kwh": round(spec.capacity_kwh, 2),
                "cash_per_year_eur": round(cash, 2),
                "extra_vs_one_less_eur": round(cash - prev_cash, 2),
                "saving_incl_wear_per_year_eur": round(cash - wear, 2),
                "cycles_per_year": round(cycles),
                "life_years": round(life, 1),
                "payback_years": round(invest / cash, 1) if cash > 0 else None,
                "lifetime_net_eur": round(cash * life - invest),
                "charged_kwh_per_year": round(res["sim_ch"] * 365 / days),
                "discharged_kwh_per_year": round(res["sim_dis"] * 365 / days),
                "baseline_per_year_eur": round(res["baseline"] * 365 / days, 2),
            })
            prev_cash = cash
        out["scenarios"][sc] = results
        best = max(results, key=lambda r: r["lifetime_net_eur"])
        out["recommended_units"][sc] = best["units"] if best["lifetime_net_eur"] > 0 else 0
    return out
