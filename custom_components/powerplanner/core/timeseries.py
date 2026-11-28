"""Time-series helpers: resampling to quarters, gross-load reconstruction."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import List, Sequence, Tuple

from .models import QUARTER

Point = Tuple[datetime, float]


def resample_to_quarters(points: Sequence[Point], interval: timedelta, kind: str = "rate") -> List[Point]:
    """Resample interval-start series to 15 minutes.

    kind="rate": the value holds for the whole interval (prices, EUR/kWh).
    kind="energy": the value is an amount over the interval and is split evenly (kWh).
    Works on aware datetimes, so DST days (92/100 quarters) come out right.
    """
    if interval % QUARTER:
        raise ValueError("interval must be a multiple of 15 minutes")
    if kind not in ("rate", "energy"):
        raise ValueError("kind must be 'rate' or 'energy'")
    n = interval // QUARTER
    out: List[Point] = []
    for start, value in points:
        if start.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        v = value / n if kind == "energy" else value
        out.extend((start + i * QUARTER, v) for i in range(n))
    return out


def gross_load_w(p1_net_w: float, pv_w: float, batt_w: float) -> float:
    """Gross household load = P1_net + PV + P_batt.

    P1_net positive = import, PV >= 0, P_batt positive = discharge, negative = charge.
    """
    return p1_net_w + pv_w + batt_w
