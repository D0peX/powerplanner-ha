"""The README example days (tools/examples.py) do what the README says they do."""

from __future__ import annotations

from core import reasons as R
from core.models import Mode
from tools.examples import TZ, by_key


def _hour(q) -> float:
    t = q.start.astimezone(TZ)
    return t.hour + t.minute / 60


def _dis(q) -> bool:
    return q.power_w > 1


def _chg(q) -> bool:
    return q.power_w < -1


def test_thin_margin_idles_all_day_with_reason():
    p = by_key("thin_margin").run().plan
    assert all(q.mode == Mode.IDLE and q.reason == R.IDLE_MARGIN_TOO_LOW for q in p.quarters)
    assert abs(p.savings_eur) < 1e-9
    assert "min_margin 3.0 ct" in p.quarters[0].explanation


def test_two_peaks_cycles_twice():
    r = by_key("two_peaks").run()
    qs = r.plan.quarters
    morning = [q for q in qs if 7 <= _hour(q) < 9]
    evening = [q for q in qs if 17 <= _hour(q) < 21]
    assert all(_dis(q) for q in morning) and all(_dis(q) for q in evening)
    assert not any(_dis(q) for q in qs if not (7 <= _hour(q) < 9 or 17 <= _hour(q) < 21))
    assert any(_chg(q) for q in qs if _hour(q) < 7)
    assert any(_chg(q) for q in qs if 9 <= _hour(q) < 17), "refills between the peaks"
    bat = r.example.bat
    assert morning[-1].soc_end_kwh < bat.e_min + 0.05 and evening[-1].soc_end_kwh < bat.e_min + 0.05
    assert {w.kind for w in r.windows} == {"discharge"} and len(r.windows) == 2


def test_solar_2027_stores_sun_never_grid():
    r = by_key("solar_2027").run()
    qs = r.plan.quarters
    assert not any(q.mode == Mode.CHARGE_GRID for q in qs)
    absorb = [q for q in qs if q.mode == Mode.ABSORB_PV]
    assert absorb and all(11 <= _hour(q) < 15 for q in absorb), "fills from the cheapest surplus"
    assert any(q.reason == R.EXPORT_BETTER_THAN_STORE for q in qs if _hour(q) < 11)
    assert all(q.grid_kwh >= -1e-9 for q in qs if _dis(q)), "never discharges into the grid"
    assert max(q.soc_end_kwh for q in qs) > r.example.bat.e_max - 0.05
    assert any(_dis(q) for q in qs if _hour(q) >= 19)


def test_negative_prices_make_room_then_absorb():
    r = by_key("negative_prices").run()
    qs, ivs = r.plan.quarters, r.intervals
    assert any(q.reason == R.FREE_CAPACITY_FOR_NEG_PRICE for q in qs if _hour(q) < 11)
    assert min(q.soc_end_kwh for q in qs if _hour(q) < 11) < r.example.bat.e_max - 1.0
    assert all(iv.p_exp < 0 for q, iv in zip(qs, ivs) if q.mode == Mode.ABSORB_PV)
    at_15 = next(q for q in qs if _hour(q) == 14.75)
    assert at_15.soc_end_kwh > r.example.bat.e_max - 0.05, "full again after the negative hours"
    assert all(q.grid_kwh >= -1e-9 for q in qs if _dis(q))
