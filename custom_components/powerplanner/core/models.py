"""Data models for the pure planner core. Never import homeassistant here."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import List, Optional

QUARTER = timedelta(minutes=15)
QUARTER_H = 0.25


class Mode(str, Enum):
    """Per-quarter battery strategy (CLAUDE.md section 3)."""

    IDLE = "IDLE"
    SELF_CONSUME = "SELF_CONSUME"
    ABSORB_PV = "ABSORB_PV"
    CHARGE_GRID = "CHARGE_GRID"
    DISCHARGE = "DISCHARGE"


@dataclass(frozen=True)
class Interval:
    """Planner input for one quarter. Energies are AC kWh within the quarter.

    load_kwh is gross household load, pv_kwh is PV production (both >= 0, P50).
    Prices are all-in EUR/kWh; p_exp is the value of one exported kWh (may be negative).
    """

    start: datetime
    p_imp: float
    p_exp: float
    load_kwh: float = 0.0
    pv_kwh: float = 0.0
    # Uncertainty band of the net load (load - PV), shown only; the DP plans on P50 (CLAUDE.md 5).
    net_p10_kwh: Optional[float] = None
    net_p90_kwh: Optional[float] = None

    def __post_init__(self) -> None:
        if self.start.tzinfo is None:
            raise ValueError("Interval.start must be timezone-aware")
        if self.load_kwh < 0 or self.pv_kwh < 0:
            raise ValueError("load_kwh and pv_kwh must be >= 0")

    @property
    def net_kwh(self) -> float:
        """Load minus PV: > 0 deficit (would import), < 0 surplus (would export)."""
        return self.load_kwh - self.pv_kwh

    @property
    def deficit_kwh(self) -> float:
        return max(self.net_kwh, 0.0)

    @property
    def surplus_kwh(self) -> float:
        return max(-self.net_kwh, 0.0)


@dataclass(frozen=True)
class BatterySpec:
    """Battery as the connector reports it, plus economic parameters.

    min_soc/max_soc are fractions of capacity. max_*_w are AC limits read from the
    battery connector. wear is EUR per AC kWh discharged (CLAUDE.md section 2).
    """

    capacity_kwh: float
    min_soc: float
    max_soc: float
    max_charge_w: float
    max_discharge_w: float
    eta_rt: float
    wear_eur_per_kwh: float
    allow_grid_export: bool = False
    # Constant self-consumption (W, DC). Above the floor it drains the stored energy; at the
    # floor the device recharges itself from the grid (core/standby.py). 0 = not modelled.
    standby_w: float = 0.0

    def __post_init__(self) -> None:
        if self.standby_w < 0:
            raise ValueError("standby_w must be >= 0")
        if not 0 < self.eta_rt <= 1:
            raise ValueError("eta_rt must be in (0, 1]")
        if not 0 <= self.min_soc < self.max_soc <= 1:
            raise ValueError("need 0 <= min_soc < max_soc <= 1")

    @property
    def eta_c(self) -> float:
        return math.sqrt(self.eta_rt)

    @property
    def eta_d(self) -> float:
        return math.sqrt(self.eta_rt)

    @property
    def e_min(self) -> float:
        return self.capacity_kwh * self.min_soc

    @property
    def e_max(self) -> float:
        return self.capacity_kwh * self.max_soc

    @property
    def usable_kwh(self) -> float:
        return self.e_max - self.e_min


@dataclass(frozen=True)
class PlannerConfig:
    """User-visible planner knobs with documented defaults (no hidden constants)."""

    min_margin_eur_per_kwh: float = 0.03
    soc_step_kwh: float = 0.05
    # Terminal value: this percentile of import prices in the horizon (CLAUDE.md section 2).
    terminal_percentile: float = 0.25
    # A horizon shorter than this is flagged partial (tomorrow's prices not yet known).
    full_horizon_hours: float = 24.0


@dataclass(frozen=True)
class QuarterPlan:
    """Planner output for one quarter.

    power_w uses the P_batt convention: positive = discharge, negative = charge (AC).
    grid_kwh: positive = import, negative = export.
    stored_value is the forward value of one more deliverable kWh in the battery after this
    quarter (net of wear and min_margin hurdle), EUR/kWh.
    """

    start: datetime
    mode: Mode
    power_w: float
    soc_start_kwh: float
    soc_end_kwh: float
    grid_kwh: float
    cost_eur: float
    margin_eur_per_kwh: Optional[float]
    stored_value_eur_per_kwh: float
    reason: str
    explanation: str


@dataclass
class Plan:
    quarters: List[QuarterPlan] = field(default_factory=list)
    partial_horizon: bool = False
    terminal_value_eur_per_kwh: float = 0.0
    total_cost_eur: float = 0.0
    baseline_cost_eur: float = 0.0  # same quarters without a battery

    @property
    def savings_eur(self) -> float:
        return self.baseline_cost_eur - self.total_cost_eur
