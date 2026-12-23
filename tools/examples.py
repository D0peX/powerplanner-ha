"""Example days for the README, built from the planner test scenarios (CLAUDE.md section 8).

Each example is a full local day of quarters with synthetic but realistic prices, load and
solar. `tests/tools/test_examples.py` asserts the behaviour the README describes, so the README
pictures cannot silently drift from what the planner does. `tools/readme_charts.py` renders them.

Prices are all-in import prices; export follows the Dutch tariff profile of the example's date
(netting in 2026, market price x VAT from 2027). Solar is spread over a sun-elevation shape for
the centre of the Netherlands (not any real address).
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Optional
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "powerplanner"))

from core.dispatch import Window, windows  # noqa: E402
from core.models import QUARTER, BatterySpec, Interval, Plan, PlannerConfig  # noqa: E402
from core.planner import plan  # noqa: E402
from core.solar import spread_total  # noqa: E402
from core.tariff import nl_profile  # noqa: E402

TZ = ZoneInfo("Europe/Amsterdam")
LAT, LON = 52.1, 5.2  # centre of the Netherlands, for the sun shape only
TARIFF = nl_profile()


def battery(**kw) -> BatterySpec:
    """Reference battery as the README describes it: 5.12 kWh, 12 % floor, 85 %, wear 4 ct."""
    args = dict(capacity_kwh=5.12, min_soc=0.12, max_soc=1.0, max_charge_w=1500,
                max_discharge_w=1000, eta_rt=0.85, wear_eur_per_kwh=0.04)
    args.update(kw)
    return BatterySpec(**args)


@dataclass
class Example:
    key: str
    title: str
    summary: str
    tests: str  # CLAUDE.md section 8 numbers this example illustrates
    day: datetime
    price: Callable[[float], float]  # local hour (fractional) -> all-in import EUR/kWh
    load_w: Callable[[float], float]  # local hour -> household load W
    pv_kwh: float = 0.0
    start_soc: float = 0.12  # fraction of capacity
    bat: BatterySpec = field(default_factory=battery)
    export: Optional[Callable[[float, float], float]] = None  # (hour, p_imp) -> p_exp override

    def intervals(self) -> List[Interval]:
        start = self.day
        qs = []
        t = start.astimezone(timezone.utc)
        while t.astimezone(TZ).date() == start.date():
            qs.append(t)
            t += QUARTER
        pv = [v for _, v in spread_total(self.pv_kwh, qs, LAT, LON)]
        out = []
        for i, ts in enumerate(qs):
            loc = ts.astimezone(TZ)
            h = loc.hour + loc.minute / 60
            p_imp = self.price(h)
            if self.export is not None:
                p_exp = self.export(h, p_imp)
            else:
                p_exp = TARIFF.export_price(TARIFF.market_from_import(p_imp, ts), ts)
            out.append(Interval(ts, p_imp, p_exp, self.load_w(h) / 4000, pv[i]))
        return out

    def run(self) -> "Result":
        ivs = self.intervals()
        soc = self.bat.capacity_kwh * self.start_soc
        p = plan(ivs, self.bat, soc, PlannerConfig())
        return Result(self, ivs, p, windows(p, ivs, self.bat, PlannerConfig().min_margin_eur_per_kwh))


@dataclass
class Result:
    example: Example
    intervals: List[Interval]
    plan: Plan
    windows: List[Window]

    def hours(self) -> List[float]:
        out = []
        for iv in self.intervals:
            loc = iv.start.astimezone(TZ)
            out.append(loc.hour + loc.minute / 60)
        return out


def _steps(*pairs: tuple) -> Callable[[float], float]:
    """Piecewise constant: _steps((0, a), (7, b), (9, a)) = a before 7, b from 7 to 9, then a."""
    def f(h: float) -> float:
        v = pairs[0][1]
        for start, val in pairs:
            if h >= start:
                v = val
        return v
    return f


# Household load shapes (W): heat-pump household in a cold month, and a mild/summer day.
WINTER_LOAD = _steps((0, 480), (6, 1000), (9, 600), (17, 1200), (22, 600))
SUMMER_LOAD = _steps((0, 300), (7, 500), (9, 350), (17, 1000), (23, 300))

EXAMPLES: List[Example] = [
    Example(
        key="thin_margin",
        title="Thin margin: do nothing, and say why",
        summary="The cheapest quarter is 33 ct and the dearest 41 ct. After 15 % loss and 4 ct "
                "wear, moving a kWh earns nothing, so the battery stays idle all day and every "
                "quarter carries the reason IDLE_MARGIN_TOO_LOW with the numbers.",
        tests="1, 7 (failures 1, 7)",
        day=datetime(2026, 11, 28, tzinfo=TZ),
        price=_steps((0, 0.34), (6, 0.36), (8, 0.35), (11, 0.33), (16, 0.37), (17, 0.41),
                     (17.5, 0.38), (20, 0.35), (22, 0.34)),
        load_w=WINTER_LOAD,
        start_soc=0.12,
    ),
    Example(
        key="two_peaks",
        title="Two peaks: use the morning peak too, refill in between",
        summary="Night and afternoon at 40 ct, 60 ct from 07:00 to 09:00, 87 ct from 17:00 to "
                "21:00. Charging at 40 ct costs 40 / 0.85 + 4 = 51 ct per delivered kWh, so both "
                "peaks pay. The battery charges just before 07:00, empties in the morning peak, "
                "refills in the afternoon (solar first, the grid tops up last) and empties again "
                "in the evening. Without a cheap afternoon it would hold the energy for 17:00.",
        tests="2, 5, 9, 10",
        day=datetime(2027, 3, 15, tzinfo=TZ),
        price=_steps((0, 0.40), (7, 0.60), (9, 0.40), (17, 0.87), (21, 0.40)),
        load_w=WINTER_LOAD,
        pv_kwh=5.0,
    ),
    Example(
        key="solar_2027",
        title="Sunny day after netting ends: store the sun, never export the battery",
        summary="From 2027 an exported kWh earns the market price (6-14 ct here) while a bought "
                "kWh costs 19-32 ct. The battery covers the night, lets the small morning surplus "
                "go (exporting at 14 ct beats storing it when 6 ct surplus follows), fills from "
                "the cheapest midday surplus and covers the evening. It never charges from the "
                "grid and never discharges into the grid. What is left at midnight is kept for "
                "the night: tomorrow's prices are not known at 00:00 (they arrive at about 13:00, and "
                "the next plan uses them).",
        tests="6, 18 (failure 5)",
        day=datetime(2027, 6, 12, tzinfo=TZ),
        price=_steps((0, 0.24), (6, 0.27), (9, 0.22), (11, 0.19), (15, 0.23), (18, 0.32),
                     (21, 0.27), (23, 0.24)),
        load_w=SUMMER_LOAD,
        pv_kwh=22.0,
        start_soc=0.30,
    ),
    Example(
        key="negative_prices",
        title="Negative prices at noon: empty first, then absorb",
        summary="The market price is below zero from 11:00 to 15:00, so exporting costs money "
                "(-5 ct). The battery starts full and covers the night and morning load to make "
                "room (FREE_CAPACITY_FOR_NEG_PRICE), then absorbs in the negative hours and is "
                "full for the evening. Honest limit: the house only uses about 1.3 kWh before "
                "noon and the battery never discharges into the grid, so most of the surplus "
                "still goes out at a negative price. Only curtailing the inverter avoids that "
                "(not supported yet).",
        tests="7, 19",
        day=datetime(2027, 5, 9, tzinfo=TZ),
        price=_steps((0, 0.26), (7, 0.30), (9, 0.22), (11, 0.08), (15, 0.22), (18, 0.33),
                     (21, 0.27)),
        load_w=SUMMER_LOAD,
        pv_kwh=24.0,
        start_soc=1.0,
    ),
]


def by_key(key: str) -> Example:
    return next(e for e in EXAMPLES if e.key == key)
