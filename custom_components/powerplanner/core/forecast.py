"""Load forecast v1 and planner-input assembly (pure Python).

Load: without a PV actual (reference scenario) only **net load** = grid import - grid export +
battery discharge - battery charge is observable (CLAUDE.md section 4). v1 forecasts it as the
median per local hour of day over the last N days. Known limitation: on sunny days the history
already contains PV, so daytime net load underestimates gross load while the PV forecast is
subtracted again. Harmless in winter; to be replaced by a PV-aware model (roadmap step 4).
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
class LoadProfile:
    """Net load in kWh per local hour of day (0-23), plus how many days it is based on."""

    kwh_per_hour: Mapping[int, float]
    days: int

    def quarter_kwh(self, ts: datetime, tz: ZoneInfo, fallback_kwh: float) -> float:
        h = self.kwh_per_hour.get(ts.astimezone(tz).hour)
        return fallback_kwh if h is None else h / 4


def net_load_hourly(imp: Mapping[datetime, float], exp: Mapping[datetime, float],
                    charge: Mapping[datetime, float], discharge: Mapping[datetime, float]) -> List[Point]:
    """Hourly net load from per-hour energy changes (kWh). Hours missing grid import are dropped."""
    out = []
    for t in sorted(imp):
        v = imp[t] - exp.get(t, 0.0) + discharge.get(t, 0.0) - charge.get(t, 0.0)
        out.append((t, v))
    return out


def build_load_profile(hourly: Sequence[Point], tz: ZoneInfo, min_days: int = 2) -> Optional[LoadProfile]:
    """Median net load per local hour. Negative hours (PV export) count as 0 load.

    Returns None with fewer than `min_days` samples for some hour (caller falls back).
    """
    by_hour: Dict[int, List[float]] = {h: [] for h in range(24)}
    days = set()
    for t, v in hourly:
        loc = t.astimezone(tz)
        by_hour[loc.hour].append(max(v, 0.0))
        days.add(loc.date())
    if any(len(v) < min_days for v in by_hour.values()):
        return None
    return LoadProfile({h: statistics.median(v) for h, v in by_hour.items()}, len(days))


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
                    pv_kwh: Optional[Mapping[datetime, float]] = None) -> List[Interval]:
    """Planner intervals; quarters are keyed by UTC start."""
    pv_kwh = pv_kwh or {}
    out = []
    for (t, pi), pe in zip(p_imp, p_exp):
        t = t.astimezone(timezone.utc)
        load = profile.quarter_kwh(t, tz, fallback_load_kwh) if profile else fallback_load_kwh
        out.append(Interval(t, pi, pe, load_kwh=max(load, 0.0), pv_kwh=max(pv_kwh.get(t, 0.0), 0.0)))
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
