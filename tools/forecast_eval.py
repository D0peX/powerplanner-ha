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

Variant names: <stat><days>[-signed][-daytype][-pvfc|-pvaware], stat = median | mean | trim
(see core.forecast.ProfileMethod). PV suffixes need --irradiance, --irradiance-forecast (Open-Meteo
hourly `shortwave_radiation` JSON, archive and historical-forecast API), --lat/--lon (round them:
the files and coordinates stay out of the repo) and --pv-k:
  -pvfc     what HA does today: profile on net load (past PV inside) minus the PV forecast
  -pvaware  profile on estimated load = net + PV estimate of those past hours, minus the PV forecast
  -pvaware-fc  as -pvaware, but the past PV estimate is the PV *forecast* of those hours (what the live
            integration has: it logs the forecast per quarter, there is no PV actual)
PV estimate = k x measured irradiance; PV forecast = k x forecast irradiance, as a day total spread
over the day's remaining quarters by sun elevation (like the live Forecast.Solar totals).
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "powerplanner"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.forecast import ProfileMethod, build_load_profile  # noqa: E402
from core.models import BatterySpec, PlannerConfig  # noqa: E402
from core.models import QUARTER, Interval  # noqa: E402
from core.simulate import DEFAULT_TZ as TZ, Forecaster, Row, hourly_net_load, run  # noqa: E402
from core.solar import sun_weight  # noqa: E402
from tools.backtest import read_rows  # noqa: E402

DEFAULT_VARIANTS = ["median7", "mean7", "trim7", "median14", "trim14", "median14-daytype",
                    "median7-signed", "trim14-signed"]
BANDS = [("night 0-6", 0, 6), ("morning 6-10", 6, 10), ("day 10-16", 10, 16),
         ("evening 16-22", 16, 22), ("late 22-24", 22, 24)]
SUNNY_EXPORT_KWH = 1.0


def pv_flag(name: str) -> Optional[str]:
    for f in ("pvaware-fc", "pvaware", "pvfc"):
        if name.endswith("-" + f):
            return f
    return None


class PVModel:
    """PV estimate (past) and PV forecast (ahead) from hourly irradiance, kWh per UTC hour start."""

    def __init__(self, archive: str, forecast: str, k: float, lat: float, lon: float) -> None:
        self.k, self.lat, self.lon = k, lat, lon
        self.act = self._load(archive)
        self.fc = self._load(forecast)
        self._cache: Dict[tuple, Dict[datetime, float]] = {}

    @staticmethod
    def _load(path: str) -> Dict[datetime, float]:
        h = json.load(open(path))["hourly"]
        # Open-Meteo radiation at time T is the mean of the preceding hour: key by hour start T - 1 h.
        return {datetime.fromisoformat(t).replace(tzinfo=timezone.utc) - timedelta(hours=1): (v or 0.0) / 1000
                for t, v in zip(h["time"], h["shortwave_radiation"])}

    def estimate(self, hour: datetime, from_forecast: bool = False) -> float:
        return self.k * (self.fc if from_forecast else self.act).get(hour, 0.0)

    def quarters(self, day: date, now: datetime) -> Dict[datetime, float]:
        """Forecast PV per quarter of local `day` from `now` on: the day's remaining forecast total
        spread by sun elevation."""
        start_hour = now.replace(minute=0, second=0, microsecond=0)
        key = (day, start_hour)
        if key not in self._cache:
            d0 = datetime(day.year, day.month, day.day, tzinfo=TZ).astimezone(timezone.utc)
            d1 = datetime.combine(day + timedelta(days=1), datetime.min.time(), TZ).astimezone(timezone.utc)
            frm = max(d0, start_hour)
            total, t = 0.0, frm
            while t < d1:
                total += self.k * self.fc.get(t, 0.0)
                t += timedelta(hours=1)
            qs, t = [], frm
            while t < d1:
                qs.append(t)
                t += QUARTER
            w = [sun_weight(q, self.lat, self.lon) for q in qs]
            sw = sum(w)
            if len(self._cache) > 5000:
                self._cache.clear()
            self._cache[key] = {q: (total * wi / sw if sw > 0 else 0.0) for q, wi in zip(qs, w)}
        return self._cache[key]

    def quarter(self, ts: datetime, now: datetime) -> float:
        return self.quarters(ts.astimezone(TZ).date(), now).get(ts, 0.0)


class PVForecaster(Forecaster):
    """Backtest forecaster with a PV forecast: pvfc (live today) or pvaware (no double PV)."""

    def __init__(self, rows: List[Row], method: ProfileMethod, pv: PVModel, flag: str) -> None:
        super().__init__(rows, tz=TZ, method=method)
        self.pv = pv
        if flag in ("pvaware", "pvaware-fc"):
            self.hourly = [(t, v + pv.estimate(t, flag == "pvaware-fc")) for t, v in self.hourly]

    def interval(self, r: Row, now: datetime) -> Interval:
        prof = self.profile(now)
        n = prof.quarter_kwh(r.ts, self.tz, self.fallback) if prof else self.fallback
        pv = self.pv.quarter(r.ts, now)
        return Interval(r.ts, r.p_imp, r.p_exp, load_kwh=max(n, 0.0), pv_kwh=pv + max(-n, 0.0))


def parse_variant(name: str) -> ProfileMethod:
    name = re.sub(r"-(pvfc|pvaware-fc|pvaware)$", "", name)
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


def accuracy(rows: Sequence[Row], method: ProfileMethod, pv: Optional[PVModel] = None,
             flag: Optional[str] = None) -> dict:
    """Rolling day-ahead accuracy of one variant (kWh per hour)."""
    hourly = hourly_net_load(list(rows))
    if flag in ("pvaware", "pvaware-fc"):
        hourly = [(t, v + pv.estimate(t, flag == "pvaware-fc")) for t, v in hourly]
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
        pv_h: Dict[int, float] = defaultdict(float)
        if flag:
            d0 = datetime(d.year, d.month, d.day, tzinfo=TZ).astimezone(timezone.utc)
            for q, v in pv.quarters(d, d0).items():
                pv_h[q.astimezone(TZ).hour] += v
        for h, y in by_day[d].items():
            table = prof.weekend if prof.weekend is not None and d.weekday() >= 5 else prof.kwh_per_hour
            f = table[h] - pv_h[h]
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
    flag = None if variant == "oracle" else pv_flag(variant)
    fc = None
    if flag:
        pv = PVModel(args["irr"], args["irr_fc"], args["pv_k"], args["lat"], args["lon"])
        fc = PVForecaster(rows, parse_variant(variant), pv, flag)
    bat = BatterySpec(5.12, 0.12, 1.0, charge_w, discharge_w, args["eta"], args["wear"],
                      standby_w=args["standby_w"])
    cfg = PlannerConfig(min_margin_eur_per_kwh=args["min_margin"])
    load = "oracle" if variant == "oracle" else "forecast"
    method = None if variant == "oracle" else parse_variant(variant)
    res = run(rows, bat, cfg, 0.5, 15, 4, load, "follow", 0.01, None, args["standby_w"], method=method,
              forecaster=fc)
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
    ap.add_argument("--irradiance", help="Open-Meteo archive JSON (hourly shortwave_radiation)")
    ap.add_argument("--irradiance-forecast", help="Open-Meteo historical-forecast JSON")
    ap.add_argument("--lat", type=float)
    ap.add_argument("--lon", type=float)
    ap.add_argument("--pv-k", type=float, default=3.4, help="kWh PV per kWh/m2 horizontal irradiance")
    a = ap.parse_args(argv)
    variants = a.variants.split(",")
    pv = None
    if any(pv_flag(v) for v in variants):
        if not (a.irradiance and a.irradiance_forecast and a.lat is not None and a.lon is not None):
            ap.error("PV variants need --irradiance, --irradiance-forecast, --lat and --lon")
        pv = PVModel(a.irradiance, a.irradiance_forecast, a.pv_k, a.lat, a.lon)
    rows = read_rows(a.input, None, "asis")
    print(f"{len(rows)} quarters, {rows[0].ts:%Y-%m-%d} .. {rows[-1].ts:%Y-%m-%d}\n")
    print("Accuracy, kWh per hour (bias = forecast - measured; MAE), rolling day-ahead:")
    cols = ["all", "sunny", "dull"] + [n for n, _, _ in BANDS]
    print(f"{'variant':<20}" + "".join(f"{c:>17}" for c in cols) + f"{'deficit':>17}")
    for v in variants:
        acc = accuracy(rows, parse_variant(v), pv, pv_flag(v))
        cells = "".join(f"{acc[c][0]:+8.3f} {acc[c][1]:7.3f} " if acc.get(c) else f"{'-':>17}" for c in cols)
        dfc = acc["deficit"]
        print(f"{v:<20}{cells}{dfc[0]:+8.3f} {dfc[1]:7.3f}")
    print(f"(sunny = export > {SUNNY_EXPORT_KWH} kWh that day; deficit = error on max(net, 0))")
    if not a.money:
        return
    params = {"eta": a.eta, "wear": a.wear, "min_margin": a.min_margin, "standby_w": a.standby_w,
              "irr": a.irradiance, "irr_fc": a.irradiance_forecast, "pv_k": a.pv_k, "lat": a.lat, "lon": a.lon}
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
