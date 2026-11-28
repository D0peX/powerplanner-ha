"""Convert a Home Assistant history export to the quarter format of CLAUDE.md section 8b.

Input: CSV with columns entity_id,state,last_changed (UTC ISO 8601). HA mixes two kinds of
rows in one export:
  - raw states (recent ~10 days, `purge_keep_days`): one row per state change;
  - hourly long-term statistics (older): one row per hour, labelled with the hour start.
    For measurement sensors (power, price, SOC) the value is the **mean over that hour**;
    for energy counters (total_increasing) it is the **state at the end of that hour**.
    (Checked on a Nov 2026 export: counter differences match the P1 hourly mean of the
    labelled hour; verify on other HA versions.)

Processing:
  - power (W), price, SOC: step function (value holds until the next row). Power is
    integrated into kWh per quarter and split by sign. Price is sampled at the quarter
    midpoint (HA updates arrive seconds after the boundary).
  - energy counters (--imp/--exp, comma-separated, e.g. tariff 1 and 2): statistics rows are
    shifted +1 h to the end of their hour, then the counter is interpolated linearly at quarter
    boundaries. Counter resets (negative steps) count as 0. Counters keep import and export
    separate within a quarter, so they are preferred over P1 power for grid energy.
  - `unavailable`/`unknown` rows are dropped (previous value holds).
Hourly statistics lose detail: battery charge and discharge within one hour are netted, and the
hour's energy is spread evenly over its 4 quarters.

Usage:
  python -m tools.ha_history IN.csv OUT.csv --price sensor.price [--p1 sensor.p1] [--batt sensor.batt] \
      [--imp sensor.t1,sensor.t2 --exp sensor.e1,sensor.e2] [--soc sensor.soc] [--pv sensor.pv] \
      [--start ISO] [--end ISO]
"""

from __future__ import annotations

import argparse
import bisect
import csv
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence, Tuple

Q = timedelta(minutes=15)
H = timedelta(hours=1)
Series = List[Tuple[datetime, float]]
COLUMNS = ["ts", "p_imp_eur_kwh", "p_exp_eur_kwh", "grid_import_kwh", "grid_export_kwh", "pv_kwh",
           "batt_charge_kwh", "batt_discharge_kwh", "soc_pct", "source"]


def parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def load_history(path: str) -> Tuple[Dict[str, Series], datetime]:
    """Return per-entity sorted series and the last timestamp in the file."""
    out: Dict[str, Series] = defaultdict(list)
    last = datetime.min.replace(tzinfo=timezone.utc)
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            t = parse_ts(row["last_changed"])
            last = max(last, t)
            try:
                v = float(row["state"])
            except ValueError:
                continue  # unavailable / unknown: previous value holds
            out[row["entity_id"]].append((t, v))
    for s in out.values():
        s.sort()
    return dict(out), last


def detect_raw_start(hist: Dict[str, Series], max_stat_gap: timedelta = timedelta(minutes=50)) -> Optional[datetime]:
    """Start of the raw-state era: earliest first gap shorter than an hour in any entity.

    Before it, rows are hourly statistics. Returns None if no entity has sub-hour rows.
    """
    found = []
    for s in hist.values():
        for (a, _), (b, _) in zip(s, s[1:]):
            if b - a < max_stat_gap:
                found.append(a)
                break
    return min(found) if found else None


def floor_q(t: datetime) -> datetime:
    return t.replace(minute=t.minute - t.minute % 15, second=0, microsecond=0)


def ceil_q(t: datetime) -> datetime:
    f = floor_q(t)
    return f if f == t else f + Q


def integrate(series: Series, start: datetime, end: datetime) -> Dict[datetime, Tuple[float, float]]:
    """Integrate a W series step-wise into {quarter: (positive_kWh, negative_kWh)} on [start, end)."""
    bins: Dict[datetime, List[float]] = defaultdict(lambda: [0.0, 0.0])
    nxt = series[1:] + [(end, 0.0)]
    for (t, v), (t2, _) in zip(series, nxt):
        t, t2 = max(t, start), min(t2, end)
        while t < t2:
            q = floor_q(t)
            seg = min(q + Q, t2)
            kwh = v * (seg - t).total_seconds() / 3.6e6
            bins[q][0 if v >= 0 else 1] += abs(kwh)
            t = seg
    return {q: (a, b) for q, (a, b) in bins.items()}


def value_at(series: Series, t: datetime) -> Optional[float]:
    i = bisect.bisect_right([x for x, _ in series], t) - 1
    return series[i][1] if i >= 0 else None


def counter_series(series: Series, raw_start: Optional[datetime]) -> Series:
    """Move statistics rows (before raw_start) to the end of their hour."""
    if raw_start is None:
        return [(t + H, v) for t, v in series]
    return sorted((t + H if t < raw_start else t, v) for t, v in series)


def interp(series: Series, times: List[datetime], t: datetime) -> Optional[float]:
    i = bisect.bisect_right(times, t)
    if i == 0:
        return None
    if i == len(series):
        return series[-1][1]
    (t0, v0), (t1, v1) = series[i - 1], series[i]
    if t1 == t0:
        return v1
    return v0 + (v1 - v0) * (t - t0).total_seconds() / (t1 - t0).total_seconds()


def counter_energy(series: Series, start: datetime, end: datetime) -> Dict[datetime, float]:
    """kWh per quarter from a cumulative counter (linear interpolation, resets -> 0)."""
    times = [t for t, _ in series]
    out: Dict[datetime, float] = {}
    q = start
    prev = interp(series, times, q)
    while q < end:
        cur = interp(series, times, q + Q)
        d = (cur - prev) if (cur is not None and prev is not None) else 0.0
        out[q] = d if d > 0 else 0.0
        prev, q = cur, q + Q
    return out


def to_quarter_rows(hist: Dict[str, Series], last: datetime, p1: Optional[str], batt: Optional[str],
                    price: str, pv: Optional[str] = None, soc: Optional[str] = None,
                    imp: Sequence[str] = (), exp: Sequence[str] = (),
                    start: Optional[datetime] = None, end: Optional[datetime] = None,
                    max_price_age: timedelta = timedelta(hours=3)) -> List[dict]:
    """Build quarter rows. p1 and batt are optional (e.g. a period before the battery existed);
    without p1, import/export counters are required. Quarters whose last price row is older
    than max_price_age get an empty price (gap in the source, not a held value)."""
    if p1 is None and not (imp and exp):
        raise SystemExit("need --p1 or both --imp and --exp counters")
    required = [e for e in [p1, batt, price, pv] if e] + list(imp) + list(exp)
    missing = [e for e in required if e not in hist]
    if missing:
        raise SystemExit(f"entities not in export: {missing}; available: {sorted(hist)}")
    raw_start = detect_raw_start(hist)
    main_ents = [e for e in [p1, batt, price] if e] + list(imp)
    lo = ceil_q(max(hist[e][0][0] for e in main_ents))
    # End at the last change of a main entity; `last` (whole file) can belong to an unrelated
    # entity and would extend stale states for days.
    hi = floor_q(min(last, max(hist[e][-1][0] for e in main_ents)))
    start = max(lo, ceil_q(start)) if start else lo
    end = min(hi, floor_q(end)) if end else hi
    g = integrate(hist[p1], start, end) if p1 else {}
    b = integrate(hist[batt], start, end) if batt else {}
    s = integrate(hist[pv], start, end) if pv else {}

    def summed(entities: Sequence[str]) -> Optional[Dict[datetime, float]]:
        if not entities:
            return None
        tot: Dict[datetime, float] = defaultdict(float)
        for e in entities:
            for q, v in counter_energy(counter_series(hist[e], raw_start), start, end).items():
                tot[q] += v
        return tot

    ci, ce = summed(imp), summed(exp)
    ptimes = [t for t, _ in hist[price]]
    rows = []
    q = start
    while q < end:
        p1_imp, p1_exp = g.get(q, (0.0, 0.0))
        mid = q + Q / 2
        i = bisect.bisect_right(ptimes, mid) - 1
        pr = hist[price][i][1] if i >= 0 and mid - ptimes[i] <= max_price_age else ""
        rows.append({
            "ts": q.isoformat(),
            "p_imp_eur_kwh": pr,
            "p_exp_eur_kwh": "",
            "grid_import_kwh": round(ci[q] if ci is not None else p1_imp, 5),
            "grid_export_kwh": round(ce[q] if ce is not None else p1_exp, 5),
            "pv_kwh": round(s.get(q, (0, 0))[0], 5) if pv else "",
            "batt_charge_kwh": round(b.get(q, (0, 0))[1], 5),     # P_batt < 0 = charge
            "batt_discharge_kwh": round(b.get(q, (0, 0))[0], 5),  # P_batt > 0 = discharge
            "soc_pct": value_at(hist[soc], q) if soc and soc in hist else "",
            "source": "raw" if raw_start is not None and q >= floor_q(raw_start) else "hourly_stats",
        })
        q += Q
    return rows


def main(argv: Optional[Sequence[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--p1", help="net grid power W, + = import (optional with counters)")
    ap.add_argument("--batt", help="battery AC power W, + = discharge (omit before the battery existed)")
    ap.add_argument("--price", required=True, help="import price EUR/kWh")
    ap.add_argument("--imp", default="", help="import energy counters kWh, comma-separated")
    ap.add_argument("--exp", default="", help="export energy counters kWh, comma-separated")
    ap.add_argument("--pv", help="PV power W")
    ap.add_argument("--soc", help="battery SOC %%")
    ap.add_argument("--start", help="ISO start (inclusive), e.g. 2026-01-01T00:00+01:00")
    ap.add_argument("--end", help="ISO end (exclusive)")
    a = ap.parse_args(argv)
    hist, last = load_history(a.input)
    split = lambda x: [e for e in x.split(",") if e]  # noqa: E731
    rows = to_quarter_rows(hist, last, a.p1, a.batt, a.price, a.pv, a.soc, split(a.imp), split(a.exp),
                           parse_ts(a.start) if a.start else None, parse_ts(a.end) if a.end else None)
    with open(a.output, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)
    n_stat = sum(r["source"] == "hourly_stats" for r in rows)
    n_nop = sum(r["p_imp_eur_kwh"] == "" for r in rows)
    print(f"wrote {len(rows)} quarters {rows[0]['ts']} .. {rows[-1]['ts']} "
          f"({n_stat} from hourly statistics, {n_nop} without price) to {a.output}")


if __name__ == "__main__":
    main()
