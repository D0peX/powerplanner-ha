"""Load forecast v1 and planner-input assembly (pure Python).

Load: without a PV actual (reference scenario) only **net load** = grid import - grid export +
battery discharge - battery charge is observable (CLAUDE.md section 4). v1 forecast the median
net load per local hour over 7 days and subtracted the PV forecast from it, while that history
already had PV in it: daytime net load was 1.05 kWh/h too low on average (backtest Jan-Oct 2026).

v2 (LIVE_PROFILE): the profile is built on an *estimated load* = net load + the PV forecast that
was logged for those past hours (`PVHistory`; there is no PV actual), as a 14-day trimmed mean per
local hour; the planner then subtracts today's PV forecast once. Backtest (tools/forecast_eval.py,
variant trim14-pvaware-fc): day bias -1.05 -> +0.09 kWh/h, +EUR 0.9 to 8.4 per 10 months in all
eight scenario/power combinations. Hours without a logged PV forecast count as PV 0 (the v1 case).
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .models import QUARTER, QUARTER_H, Interval
from .tariff import TariffProfile

Point = Tuple[datetime, float]


@dataclass(frozen=True)
class ProfileMethod:
    """How the load profile is built from past hours (defaults = v1, what HA uses).

    stat: "median", "mean" or "trim" (mean without each hour's lowest and highest day).
    days: window length (the caller selects the window; kept here so a variant is one object).
    clip: negative hours (PV export) count as 0 load. Unclipped, a typical PV surplus stays in the
        profile and the forecast can predict surplus quarters (the planner then gets pv_kwh).
    daytype: separate weekday and weekend profiles (falls back to one profile while either group
        has fewer than min_days samples for some hour).
    """

    stat: str = "median"
    days: int = 7
    clip: bool = True
    daytype: bool = False

    @property
    def name(self) -> str:
        return f"{self.stat}{self.days}{'' if self.clip else '-signed'}{'-daytype' if self.daytype else ''}"


@dataclass(frozen=True)
class LoadProfile:
    """Net load in kWh per local hour of day (0-23), plus how many days it is based on.

    `weekend`: optional separate profile for Saturday and Sunday (ProfileMethod.daytype).
    """

    kwh_per_hour: Mapping[int, float]
    days: int
    weekend: Optional[Mapping[int, float]] = None
    low: Optional[Mapping[int, float]] = None   # P10 per hour of the same window (band, not a forecast)
    high: Optional[Mapping[int, float]] = None  # P90 per hour: a high-load hour, exceeded 1 day in 10

    def quarter_kwh(self, ts: datetime, tz: ZoneInfo, fallback_kwh: float) -> float:
        loc = ts.astimezone(tz)
        table = self.weekend if self.weekend is not None and loc.weekday() >= 5 else self.kwh_per_hour
        h = table.get(loc.hour)
        return fallback_kwh if h is None else h / 4

    def band_kwh(self, ts: datetime, tz: ZoneInfo) -> Optional[Tuple[float, float]]:
        """(P10, P90) load for the quarter at `ts`, or None without a band."""
        if self.low is None or self.high is None:
            return None
        h = ts.astimezone(tz).hour
        return self.low[h] / 4, self.high[h] / 4


def _quantile(values: List[float], q: float) -> float:
    """Linear-interpolation quantile (as numpy's default); small samples give a wide band."""
    v = sorted(values)
    if len(v) == 1:
        return v[0]
    x = q * (len(v) - 1)
    i = int(x)
    return v[i] if i + 1 >= len(v) else v[i] + (v[i + 1] - v[i]) * (x - i)


def _stat(values: List[float], stat: str) -> float:
    if stat == "median":
        return statistics.median(values)
    if stat == "mean":
        return statistics.fmean(values)
    if stat == "trim":
        v = sorted(values)
        return statistics.fmean(v[1:-1]) if len(v) >= 4 else statistics.median(v)
    raise ValueError(f"unknown profile stat {stat!r}")


LIVE_PROFILE = ProfileMethod("trim", 14)


class PVHistory:
    """PV forecast per past quarter as the planner used it (kWh), for the load estimate above.

    Keyed by UTC quarter start, so re-recording a quarter (restart) does not count it twice.
    """

    def __init__(self, data: Optional[Mapping[str, float]] = None) -> None:
        self.q: Dict[str, float] = dict(data or {})

    def record(self, start: datetime, kwh: Optional[float]) -> None:
        if kwh is not None:
            self.q[start.astimezone(timezone.utc).isoformat()] = round(max(kwh, 0.0), 4)

    def prune(self, now: datetime, days: int) -> None:
        lo = now - timedelta(days=days)
        self.q = {k: v for k, v in self.q.items() if datetime.fromisoformat(k) >= lo}

    def hourly(self) -> Dict[datetime, float]:
        out: Dict[datetime, float] = {}
        for k, v in self.q.items():
            t = datetime.fromisoformat(k)
            h = t.replace(minute=0, second=0, microsecond=0)
            out[h] = out.get(h, 0.0) + v
        return out

    def to_dict(self) -> Dict[str, float]:
        return dict(self.q)


def estimated_load_hourly(net: Sequence[Point], pv: Mapping[datetime, float]) -> List[Point]:
    """Net load + the PV forecast logged for that hour (0 where none was logged)."""
    return [(t, v + pv.get(t, 0.0)) for t, v in net]


def net_load_hourly(imp: Mapping[datetime, float], exp: Mapping[datetime, float],
                    charge: Mapping[datetime, float], discharge: Mapping[datetime, float]) -> List[Point]:
    """Hourly net load from per-hour energy changes (kWh). Hours missing grid import are dropped."""
    out = []
    for t in sorted(imp):
        v = imp[t] - exp.get(t, 0.0) + discharge.get(t, 0.0) - charge.get(t, 0.0)
        out.append((t, v))
    return out


def build_load_profile(hourly: Sequence[Point], tz: ZoneInfo, min_days: int = 2,
                       method: ProfileMethod = ProfileMethod()) -> Optional[LoadProfile]:
    """Net load per local hour (median by default). Clipped: negative hours (PV export) count as 0.

    Returns None with fewer than `min_days` samples for some hour (caller falls back).
    """
    by_hour: Dict[int, List[float]] = {h: [] for h in range(24)}
    by_type: Dict[bool, Dict[int, List[float]]] = {False: {h: [] for h in range(24)},
                                                   True: {h: [] for h in range(24)}}
    days = set()
    for t, v in hourly:
        loc = t.astimezone(tz)
        x = max(v, 0.0) if method.clip else v
        by_hour[loc.hour].append(x)
        by_type[loc.weekday() >= 5][loc.hour].append(x)
        days.add(loc.date())
    if any(len(v) < min_days for v in by_hour.values()):
        return None
    base = {h: _stat(v, method.stat) for h, v in by_hour.items()}
    low = {h: _quantile(v, 0.1) for h, v in by_hour.items()}
    high = {h: _quantile(v, 0.9) for h, v in by_hour.items()}
    if not method.daytype or any(len(v) < min_days for g in by_type.values() for v in g.values()):
        return LoadProfile(base, len(days), low=low, high=high)
    return LoadProfile({h: _stat(v, method.stat) for h, v in by_type[False].items()}, len(days),
                       weekend={h: _stat(v, method.stat) for h, v in by_type[True].items()},
                       low=low, high=high)


def export_prices(p_imp: Sequence[Point], tariff: Optional[TariffProfile], mode: str) -> List[float]:
    """Export price per quarter from all-in import prices.

    mode "tariff": the tariff profile decides (netting -> equal to import; otherwise the market
    price is recovered from the all-in import price and the export rule applied).
    mode "equal": export = import (netting). mode "zero": export is worth nothing.
    """
    if mode == "equal":
        return [p for _, p in p_imp]
    if mode == "zero":
        return [0.0 for _ in p_imp]
    if mode != "tariff" or tariff is None:
        raise ValueError(f"unknown export mode {mode!r}")
    return [tariff.export_price(tariff.market_from_import(p, t), t) for t, p in p_imp]


def build_intervals(p_imp: Sequence[Point], p_exp: Sequence[float], tz: ZoneInfo,
                    profile: Optional[LoadProfile], fallback_load_kwh: float,
                    pv_kwh: Optional[Mapping[datetime, float]] = None,
                    pv_p90_fraction: Optional[float] = None) -> List[Interval]:
    """Planner intervals; quarters are keyed by UTC start.

    With a profile band, each interval gets a net-load band: P10 = low load - PV P50,
    P90 = high load - PV P90 (PV P90 = P50 x pv_p90_fraction, the conservative PV case).
    """
    pv_kwh = pv_kwh or {}
    out = []
    for (t, pi), pe in zip(p_imp, p_exp):
        t = t.astimezone(timezone.utc)
        load = profile.quarter_kwh(t, tz, fallback_load_kwh) if profile else fallback_load_kwh
        pv = max(pv_kwh.get(t, 0.0), 0.0)
        band = profile.band_kwh(t, tz) if profile else None
        lo = hi = None
        if band is not None:
            frac = 1.0 if pv_p90_fraction is None else pv_p90_fraction
            lo, hi = round(band[0] - pv, 4), round(band[1] - pv * frac, 4)
        out.append(Interval(t, pi, pe, load_kwh=max(load, 0.0), pv_kwh=pv, net_p10_kwh=lo, net_p90_kwh=hi))
    return out


def quarters_between(start: datetime, end: datetime) -> List[datetime]:
    """UTC quarter starts in [start, end)."""
    s = start.astimezone(timezone.utc)
    s = s.replace(minute=s.minute - s.minute % 15, second=0, microsecond=0)
    e = end.astimezone(timezone.utc)
    out = []
    while s < e:
        out.append(s)
        s += QUARTER
    return out


def watts_to_quarter_kwh(w: float) -> float:
    return w / 1000 * QUARTER_H


def local_midnight(ts: datetime, tz: ZoneInfo, days: int = 0) -> datetime:
    d = ts.astimezone(tz).date() + timedelta(days=days)
    return datetime(d.year, d.month, d.day, tzinfo=tz)
