"""Round-trip efficiency measured from the battery's own counters (CLAUDE.md section 2).

Energy balance over any window [t0, t1]:

    charged x eta_c - discharged / eta_d = (E(t1) - E(t0)) + drain

charged/discharged: AC counter deltas (kWh); E: stored energy from SOC (DC kWh); drain: standby
self-consumption over the window (core/standby.py). With eta_c = eta_d = e this is quadratic in e.
No commissioning date or starting SOC is needed: any window with known end points works.

The drain subtracted here must be the one the planner uses. If the planner models no standby
(0 W), the measured efficiency then contains it, which is consistent: losses counted once.

Uncertainty: SOC resolution at both ends plus the standby uncertainty over the window. The
estimate is `usable` only with enough throughput and a narrow band; otherwise the planner keeps
the configured value. Counter semantics (AC or DC side) are vendor specific and unverified for
the reference battery; the formula assumes AC counters.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

MIN_CHARGED_KWH = 8.0
MIN_DISCHARGED_KWH = 4.0
MAX_HALF_WIDTH = 0.02
PLAUSIBLE = (0.60, 0.99)


@dataclass(frozen=True)
class EfficiencyEstimate:
    eta_rt: float
    lo: float
    hi: float
    charged_kwh: float
    discharged_kwh: float
    delta_stored_kwh: float
    drain_kwh: float
    hours: float
    usable: bool
    note: str


def _solve(ch: float, dis: float, rhs: float) -> float:
    e = (rhs + math.sqrt(rhs * rhs + 4 * ch * dis)) / (2 * ch)
    return e * e


def measure_eta_rt(
    charged_kwh: float,
    discharged_kwh: float,
    stored_start_kwh: float,
    stored_end_kwh: float,
    hours: float,
    standby_w: float = 0.0,
    standby_uncertainty_w: float = 0.0,
    soc_resolution_kwh: float = 0.005,
) -> Optional[EfficiencyEstimate]:
    """Round-trip efficiency over one window, or None if the inputs make no sense."""
    ch, dis = charged_kwh, discharged_kwh
    if ch <= 0 or dis < 0 or hours <= 0:
        return None
    d_stored = stored_end_kwh - stored_start_kwh
    drain = standby_w * hours / 1000
    rhs = d_stored + drain
    if rhs * rhs + 4 * ch * dis < 0:
        return None
    eta = _solve(ch, dis, rhs)
    err = 2 * soc_resolution_kwh + standby_uncertainty_w * hours / 1000
    a, b = _solve(ch, dis, rhs - err), _solve(ch, dis, rhs + err)
    lo, hi = min(a, b), max(a, b)
    if ch < MIN_CHARGED_KWH or dis < MIN_DISCHARGED_KWH:
        usable, note = False, f"needs >= {MIN_CHARGED_KWH:.0f} kWh charged and {MIN_DISCHARGED_KWH:.0f} kWh discharged"
    elif not PLAUSIBLE[0] <= eta <= PLAUSIBLE[1]:
        usable, note = False, "implausible value (counter reset or wrong entity?)"
    elif (hi - lo) / 2 > MAX_HALF_WIDTH:
        usable, note = False, "too uncertain (SOC resolution or standby loss vs throughput)"
    else:
        usable, note = True, "measured"
    return EfficiencyEstimate(eta_rt=eta, lo=lo, hi=hi, charged_kwh=ch, discharged_kwh=dis,
                              delta_stored_kwh=d_stored, drain_kwh=drain, hours=hours,
                              usable=usable, note=note)
