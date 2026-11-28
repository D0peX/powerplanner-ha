"""PV forecast v1: spread a forecast energy total over quarters by sun elevation.

Reference scenario: the forecast integration offers totals only (energy remaining today,
energy tomorrow), updated about hourly. The planner needs kWh per quarter, so a total is
distributed proportionally to sin(sun elevation) over the quarters in a window. This is a
rule of thumb: P90 is a configurable fraction of P50 (wide band by default), to be calibrated
later against observed P1 export.

Location comes from the caller (HA: `hass.config.latitude/longitude`); never stored in the repo.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import List, Tuple

from .models import QUARTER

Point = Tuple[datetime, float]


def sun_elevation_deg(ts: datetime, lat: float, lon: float) -> float:
    """Approximate solar elevation (NOAA low-precision formulas, error < ~1 deg)."""
    t = ts.astimezone(timezone.utc)
    doy = t.timetuple().tm_yday
    hour = t.hour + t.minute / 60 + t.second / 3600
    g = 2 * math.pi / 365 * (doy - 1 + (hour - 12) / 24)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    tst = hour * 60 + eqtime + 4 * lon  # true solar time, minutes
    ha = math.radians(tst / 4 - 180)
    la = math.radians(lat)
    cos_zen = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(ha)
    return 90 - math.degrees(math.acos(max(-1.0, min(1.0, cos_zen))))


def sun_weight(start: datetime, lat: float, lon: float) -> float:
    """Relative PV weight of a quarter: sin(elevation) at its midpoint, 0 below the horizon."""
    e = sun_elevation_deg(start + QUARTER / 2, lat, lon)
    return max(math.sin(math.radians(e)), 0.0)


def solar_noon(day_start: datetime, lat: float, lon: float) -> datetime:
    """Quarter midpoint with the highest sun elevation within 24 h from day_start."""
    qs = [day_start + i * QUARTER for i in range(96)]
    return max(qs, key=lambda q: sun_elevation_deg(q + QUARTER / 2, lat, lon)) + QUARTER / 2


def spread_total(total_kwh: float, quarters: List[datetime], lat: float, lon: float,
                 shift: timedelta = timedelta(0)) -> List[Point]:
    """Distribute total_kwh over the given quarter starts by sun weight.

    `shift` moves the curve (e.g. forecast peak time minus solar noon for an east/west roof);
    the sun-down edges are kept by evaluating sin(elevation) at the shifted time.
    If the sun is below the horizon in every quarter, everything is 0 (the total is dropped:
    a remaining-today value after sunset is forecast noise, not energy).
    """
    w = [sun_weight(q - shift, lat, lon) for q in quarters]
    s = sum(w)
    if total_kwh <= 0 or s <= 0:
        return [(q, 0.0) for q in quarters]
    return [(q, total_kwh * wi / s) for q, wi in zip(quarters, w)]


def p90_from_p50(p50: List[Point], fraction: float = 0.3) -> List[Point]:
    """Conservative band: P90 (exceeded with 90 % probability) as a fraction of P50."""
    if not 0 <= fraction <= 1:
        raise ValueError("fraction must be in [0, 1]")
    return [(t, v * fraction) for t, v in p50]
