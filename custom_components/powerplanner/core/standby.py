"""Standby (self-consumption) loss of the battery, measured from SOC drift while idle.

The inverter/BMS draws a roughly constant few W. Above the SOC floor it comes out of the stored
energy; at the floor the device recharges itself from the grid (maintainer, reference battery).
So the loss is paid either way, only the price differs: the stored kWh's value above the floor,
the import price (plus charge loss) at the floor. The planner uses `BatterySpec.standby_w`.

Measurement, like the load profile, from history: stretches where the battery's AC power stays
~0 for at least `min_hours` and the SOC stays clear of the floor. Rate = total SOC drop / total
idle hours over all stretches (hours-weighted, so short noisy stretches count less). SOC
resolution (0.1 % = 5 Wh on 5 kWh) makes stretches under ~3 h unreliable.

Reference install, 28-29 Nov 2026: 41.5 -> 38.1 % in 24.3 h idle = 7.2 W; old-EMS period
6.8-7.8 W over 7 stretches.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Sequence, Tuple

Series = Sequence[Tuple[datetime, Optional[float]]]  # (time of change, value; None = unavailable)


@dataclass(frozen=True)
class StandbyEstimate:
    watts: float
    hours: float
    stretches: int


def _value_at(series: Series, t: datetime) -> Optional[float]:
    last = None
    for ts, v in series:
        if ts > t:
            break
        last = v
    return last


def estimate_standby_w(
    soc_kwh: Series,
    ac_power_w: Series,
    floor_kwh: float,
    end: datetime,
    min_hours: float = 3.0,
    idle_w: float = 15.0,
    floor_clearance_kwh: float = 0.05,
    min_total_hours: float = 6.0,
) -> Optional[StandbyEstimate]:
    """Hours-weighted standby drain in W, or None without enough idle history.

    Both series are step-wise (a value holds until the next change), sorted by time. A stretch
    is a run of ac_power samples with |P| <= idle_w; it ends at the next non-idle or unavailable
    sample (or at `end`). Stretches whose SOC rises, or ends within floor_clearance of the floor
    (the device recharges itself there), are skipped.
    """
    stretches: List[Tuple[datetime, datetime]] = []
    start: Optional[datetime] = None
    for t, p in ac_power_w:
        idle = p is not None and abs(p) <= idle_w
        if idle and start is None:
            start = t
        elif not idle and start is not None:
            stretches.append((start, t))
            start = None
    if start is not None:
        stretches.append((start, end))

    drop = hours = 0.0
    n = 0
    for a, b in stretches:
        h = (b - a).total_seconds() / 3600
        if h < min_hours:
            continue
        e0, e1 = _value_at(soc_kwh, a), _value_at(soc_kwh, b)
        if e0 is None or e1 is None or e1 > e0 or e1 < floor_kwh + floor_clearance_kwh:
            continue
        drop += e0 - e1
        hours += h
        n += 1
    if hours < min_total_hours:
        return None
    return StandbyEstimate(watts=drop / hours * 1000, hours=hours, stretches=n)
