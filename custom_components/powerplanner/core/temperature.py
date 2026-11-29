"""Outdoor-temperature correction of the net-load forecast (pure Python).

Households that heat electrically (heat pump, no gas) use far more on cold days. The 7-day
median profile (core/forecast.py) lags a cold or warm spell by days. This module fits daily
net load against heating degree days (HDD) over the recent past and shifts the profile by
`slope x (HDD forecast - HDD of the profile window)`.

Self-disabling: the correction is only used when the fit is meaningful (positive slope,
R^2 >= min_r2, enough days, enough temperature spread). A gas-heated home or a summer month
gives no usable fit, so nothing changes. No user switch (CLAUDE.md failure 8).

Reference install, Jan-Nov 2026 (319 days): 2.7 kWh per degree day below 16 C, R^2 0.79 over
the year. Live-like rolling fit: daily forecast error -22 to -26 % in the heating season, neutral
in summer (correction active on 21 % of summer days).
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import date
from typing import Optional, Sequence, Tuple

HDD_BASE_C = 16.0


def hdd(temp_c: float, base_c: float = HDD_BASE_C) -> float:
    """Heating degrees (per hour, or per day for a daily mean): max(0, base - T)."""
    return max(0.0, base_c - temp_c)


@dataclass(frozen=True)
class DegreeDayFit:
    """Daily net load = intercept + slope x HDD (kWh/day, kWh per degree day)."""

    slope_kwh_per_dd: float
    intercept_kwh: float
    r2: float
    days: int

    def hourly_correction_kwh(self, hdd_now: float, hdd_ref: float) -> float:
        """Extra net load in one hour when it is hdd_now instead of the profile's hdd_ref."""
        return self.slope_kwh_per_dd / 24.0 * (hdd_now - hdd_ref)


def fit_degree_days(daily: Sequence[Tuple[date, float, float]], min_days: int = 14,
                    min_r2: float = 0.3, min_spread_dd: float = 1.0) -> Optional[DegreeDayFit]:
    """Least squares on (day, net_load_kwh, mean_hdd). None if the fit is not usable."""
    if len(daily) < min_days:
        return None
    xs = [d[2] for d in daily]
    ys = [d[1] for d in daily]
    if max(xs) - min(xs) < min_spread_dd:
        return None
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    a = my - b * mx
    sst = sum((y - my) ** 2 for y in ys)
    r2 = 1 - sum((y - a - b * x) ** 2 for x, y in zip(xs, ys)) / sst if sst > 0 else 0.0
    if b <= 0 or r2 < min_r2:
        return None
    return DegreeDayFit(b, a, r2, len(daily))
