"""Evaluate load-forecast variants on recorded history: accuracy and money.

Accuracy: for every complete local day, the profile is built from the `days` days before it (as the
live coordinator does) and compared with the measured net load per hour. Reported: bias and MAE
(kWh/h) overall, per part of the day and for sunny vs dull days (sunny = more than 1 kWh exported
that day), plus the error on the deficit max(net, 0), which is what caps discharging in the DP.

Money: the same rolling backtest as `tools/backtest.py` (`core.simulate.run`, forecast load, follow
execution, hourly re-plan) per variant, scenario and power limit, SOC-adjusted gain vs no battery.
The oracle (perfect net-load foresight) is the upper bound.

Usage:
  python -m tools.forecast_eval QUARTERS.csv [--money] [--variants median7,trim14-signed] [--workers 8]

Variant names: <stat><days>[-signed][-daytype], stat = median | mean | trim
(see core.forecast.ProfileMethod).
"""

from __future__ import annotations

import argparse
import re
import statistics
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "powerplanner"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.forecast import ProfileMethod, build_load_profile  # noqa: E402
from core.models import BatterySpec, PlannerConfig  # noqa: E402
from core.simulate import DEFAULT_TZ as TZ, Row, hourly_net_load, run  # noqa: E402
from tools.backtest import read_rows  # noqa: E402

DEFAULT_VARIANTS = ["median7", "mean7", "trim7", "median14", "trim14", "median14-daytype",
                    "median7-signed", "trim14-signed"]
BANDS = [("night 0-6", 0, 6), ("morning 6-10", 6, 10), ("day 10-16", 10, 16),
         ("evening 16-22", 16, 22), ("late 22-24", 22, 24)]
SUNNY_EXPORT_KWH = 1.0


def parse_variant(name: str) -> ProfileMethod:
    m = re.fullmatch(r"(median|mean|trim)(\d+)((?:-signed|-daytype)*)", name)
    if not m:
        raise ValueError(f"bad variant {name!r}")
    flags = m.group(3)
    return ProfileMethod(m.group(1), int(m.group(2)), clip="-signed" not in flags, daytype="-daytype" in flags)


def _daily(rows: Sequence[Row]) -> Tuple[Dict[date, Dict[int, float]], Dict[date, float]]:
    """Measured net load per local day and hour, and export per local day."""
    by_day: Dict[date, Dict[int, float]] = defaultdict(lambda: defaultdict(float))
    export: Dict[date, float] = defaultdict(float)
    for r in rows:
        loc = r.ts.astimezone(TZ)
        by_day[loc.date()][loc.hour] += r.net_load
        export[loc.date()] += r.exp
    return by_day, export


def accuracy(rows: Sequence[Row], method: ProfileMethod) -> dict:
    """Rolling day-ahead accuracy of one variant (kWh per hour)."""
    hourly = hourly_net_load(list(rows))
    by_day, export = _daily(rows)
    days = sorted(d for d, h in by_day.items() if len(h) >= 23)
    errs: Dict[str, List[float]] = defaultdict(list)
    deficit_errs: List[float] = []
    for d in days:
        lo, hi = d - timedelta(days=method.days), d
        window = [(t, v) for t, v in hourly if lo <= t.astimezone(TZ).date() < hi]
        prof = build_load_profile(window, TZ, method=method)
        if prof is None:
            continue
        sunny = export[d] > SUNNY_EXPORT_KWH
        for h, y in by_day[d].items():
            table = prof.weekend if prof.weekend is not None and d.weekday() >= 5 else prof.kwh_per_hour
            f = table[h]
            e = f - y
            errs["all"].append(e)
            errs["sunny" if sunny else "dull"].append(e)
            errs[next(n for n, a, b in BANDS if a <= h < b)].append(e)
            deficit_errs.append(max(f, 0.0) - max(y, 0.0))
    out = {"hours": len(errs["all"]), "sunny_days": sum(1 for d in days if export[d] > SUNNY_EXPORT_KWH)}
    for k, v in errs.items():
        out[k] = (statistics.fmean(v), statistics.fmean(abs(x) for x in v), len(v)) if v else None
    out["deficit"] = (statistics.fmean(deficit_errs), statistics.fmean(abs(x) for x in deficit_errs)) \
        if deficit_errs else None
    return out


def _money(job: tuple) -> tuple:
    path, scenario, charge_w, discharge_w, variant, args = job
    rows = read_rows(path, None, scenario)
    bat = BatterySpec(5.12, 0.12, 1.0, charge_w, discharge_w, args["eta"], args["wear"],
                      standby_w=args["standby_w"])
    cfg = PlannerConfig(min_margin_eur_per_kwh=args["min_margin"])
    load = "oracle" if variant == "oracle" else "forecast"
    method = None if variant == "oracle" else parse_variant(variant)
    res = run(rows, bat, cfg, 0.5, 15, 4, load, "follow", 0.01, None, args["standby_w"], method=method)
    gain = res["baseline"] - res["sim_cost"] - res["sim_wear"] + res["sim_dsoc"] * res["mean_price"] * bat.eta_d
    return scenario, f"{charge_w:.0f}/{discharge_w:.0f}", variant, gain


def main(argv: Optional[Sequence[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input")
    ap.add_argument("--variants", default=",".join(DEFAULT_VARIANTS))
    ap.add_argument("--money", action="store_true", help="also run the backtest per variant (slow)")
    ap.add_argument("--scenarios", default="asis,nl2027")
    ap.add_argument("--limits", default="1500/1000,2500/2500", help="charge/discharge W, comma separated")
    ap.add_argument("--eta", type=float, default=0.87)
    ap.add_argument("--wear", type=float, default=0.0388)
    ap.add_argument("--min-margin", type=float, default=0.03)
    ap.add_argument("--standby-w", type=float, default=6.5)
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args(argv)
    variants = a.variants.split(",")
    rows = read_rows(a.input, None, "asis")
    print(f"{len(rows)} quarters, {rows[0].ts:%Y-%m-%d} .. {rows[-1].ts:%Y-%m-%d}\n")
    print("Accuracy, kWh per hour (bias = forecast - measured; MAE), rolling day-ahead:")
    cols = ["all", "sunny", "dull"] + [n for n, _, _ in BANDS]
    print(f"{'variant':<20}" + "".join(f"{c:>17}" for c in cols) + f"{'deficit':>17}")
    for v in variants:
        acc = accuracy(rows, parse_variant(v))
        cells = "".join(f"{acc[c][0]:+8.3f} {acc[c][1]:7.3f} " if acc.get(c) else f"{'-':>17}" for c in cols)
        dfc = acc["deficit"]
        print(f"{v:<20}{cells}{dfc[0]:+8.3f} {dfc[1]:7.3f}")
    print(f"(sunny = export > {SUNNY_EXPORT_KWH} kWh that day; deficit = error on max(net, 0))")
    if not a.money:
        return
    params = {"eta": a.eta, "wear": a.wear, "min_margin": a.min_margin, "standby_w": a.standby_w}
    jobs = []
    for sc in a.scenarios.split(","):
        for lim in a.limits.split(","):
            c, d = (float(x) for x in lim.split("/"))
            for v in ["oracle"] + variants:
                jobs.append((a.input, sc, c, d, v, params))
    with ProcessPoolExecutor(a.workers) as ex:
        results = list(ex.map(_money, jobs))
    table: Dict[Tuple[str, str], Dict[str, float]] = defaultdict(dict)
    for sc, lim, v, gain in results:
        table[(sc, lim)][v] = gain
    print("\nMoney: SOC-adjusted gain vs no battery incl. wear, EUR (follow, hourly re-plan)")
    keys = list(table)
    print(f"{'variant':<20}" + "".join(f"{sc + ' ' + lim:>22}" for sc, lim in keys))
    for v in ["oracle"] + variants:
        print(f"{v:<20}" + "".join(f"{table[k][v]:22.2f}" for k in keys))


if __name__ == "__main__":
    main()
