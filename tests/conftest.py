from __future__ import annotations

import importlib.util

from datetime import datetime, timezone
from typing import List, Optional, Sequence, Union

import pytest

from core.models import QUARTER, BatterySpec, Interval, PlannerConfig

# HA tests need pytest-homeassistant-custom-component (HA's Python version); skip them elsewhere.
collect_ignore = [] if importlib.util.find_spec("pytest_homeassistant_custom_component") else ["ha"]

T0 = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)

Num = Union[float, Sequence[float]]


def _seq(x: Num, n: int) -> List[float]:
    if isinstance(x, (int, float)):
        return [float(x)] * n
    assert len(x) == n, f"expected {n} values, got {len(x)}"
    return [float(v) for v in x]


def make_intervals(p_imp: Sequence[float], load: Num = 0.25, pv: Num = 0.0,
                   p_exp: Optional[Num] = None, start: datetime = T0) -> List[Interval]:
    """Quarters with given import prices; p_exp defaults to p_imp (saldering, 2026)."""
    n = len(p_imp)
    pe = list(p_imp) if p_exp is None else _seq(p_exp, n)
    lo, pvv = _seq(load, n), _seq(pv, n)
    return [Interval(start + i * QUARTER, p_imp[i], pe[i], lo[i], pvv[i]) for i in range(n)]


def reference_battery(**kw) -> BatterySpec:
    """Reference scenario: Venus E 3.0, 12% floor, 1500 W charge / 1000 W discharge."""
    args = dict(capacity_kwh=5.12, min_soc=0.12, max_soc=1.0, max_charge_w=1500,
                max_discharge_w=1000, eta_rt=0.83, wear_eur_per_kwh=0.056)
    args.update(kw)
    return BatterySpec(**args)


@pytest.fixture
def battery() -> BatterySpec:
    return reference_battery()


@pytest.fixture
def config() -> PlannerConfig:
    return PlannerConfig()
