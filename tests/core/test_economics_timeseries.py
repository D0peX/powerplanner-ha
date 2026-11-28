from __future__ import annotations

import ast
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import T0, make_intervals, reference_battery

from core.economics import StoredCostTracker, round_trip_margin, wear_from_purchase
from core.models import QUARTER
from core.planner import plan
from core.timeseries import gross_load_w, resample_to_quarters

CORE = Path(__file__).resolve().parents[2] / "custom_components" / "powerplanner" / "core"


def test_core_never_imports_homeassistant():
    for f in CORE.rglob("*.py"):
        for node in ast.walk(ast.parse(f.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            assert not any(n.split(".")[0] == "homeassistant" for n in names), f


def test_wear_from_purchase():
    assert wear_from_purchase(1500, 6000, 4.5) == pytest.approx(0.0556, abs=1e-4)
    # Reference battery: EUR 1000, 6000 cycles at 90 % DoD of 5.12 kWh, eta_d = sqrt(0.83).
    assert wear_from_purchase(1000, 6000, 5.12, 0.9, 0.83 ** 0.5) == pytest.approx(0.0397, abs=1e-4)


def test_round_trip_margin_worked_example():
    assert round_trip_margin(0.33, 0.41, 0.83, 0.0) == pytest.approx(0.0124, abs=1e-4)
    assert round_trip_margin(0.33, 0.41, 0.858, 0.0) == pytest.approx(0.0254, abs=1e-4)


def test_stored_cost_example_from_claude_md():
    t = StoredCostTracker(eta_c=0.83 ** 0.5, eta_d=0.83 ** 0.5)
    t.charge(2.0, 0.20)  # 2 kWh for 40 ct
    assert t.deliverable_kwh == pytest.approx(1.66)
    assert t.eur_per_deliverable_kwh == pytest.approx(0.241, abs=1e-3)
    t.discharge(0.83)  # half of it out: average cost unchanged
    assert t.eur_per_deliverable_kwh == pytest.approx(0.241, abs=1e-3)
    t.charge(t.deliverable_kwh / 0.83, 0.10)  # same amount again, cheaper
    assert 0.12 < t.eur_per_deliverable_kwh < 0.241


# 21. Gross-load sign convention: charging, discharging and PV export give the same load.
@pytest.mark.parametrize("p1,pv,batt", [
    (2000, 0, -1500),   # charging 1500 W from grid
    (-500, 0, 1000),    # discharging 1000 W, 500 W exported
    (-1500, 2000, 0),   # PV 2000 W, 1500 W exported
    (0, 500, 0),        # PV covers exactly
])
def test_21_gross_load_sign_convention(p1, pv, batt):
    assert gross_load_w(p1, pv, batt) == 500


# 22. Hourly prices resampled to quarters give the same plan as equivalent 15-min input.
def test_22_hourly_resample_gives_same_plan():
    hourly = [0.30, 0.22, 0.20, 0.45, 0.50, 0.33]
    pts = [(T0 + timedelta(hours=i), p) for i, p in enumerate(hourly)]
    q = resample_to_quarters(pts, timedelta(hours=1))
    assert len(q) == 24 and q[4] == (T0 + 4 * QUARTER, 0.22)
    a = plan(make_intervals([v for _, v in q], load=0.3), reference_battery(), 1.0)
    b = plan(make_intervals([p for p in hourly for _ in range(4)], load=0.3), reference_battery(), 1.0)
    assert [x.power_w for x in a.quarters] == [x.power_w for x in b.quarters]


def test_resample_energy_splits_evenly():
    q = resample_to_quarters([(T0, 1.0)], timedelta(hours=1), kind="energy")
    assert [v for _, v in q] == [0.25] * 4
