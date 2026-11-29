"""Plan summary: quarter rows carry prices, segments merge equal mode+reason runs."""

from __future__ import annotations

from conftest import make_intervals, reference_battery

from core.planner import plan
from core.summary import quarter_rows, segments


def test_rows_and_segments_cover_plan():
    bat = reference_battery()
    prices = [0.18] * 8 + [0.45] * 8 + [0.30] * 8
    ivs = make_intervals(prices, load=0.4)
    p = plan(ivs, bat, soc_kwh=bat.e_min)
    rows = quarter_rows(p, ivs)
    assert len(rows) == len(p.quarters)
    assert rows[0]["price_ct"] == 18.0 and rows[8]["price_ct"] == 45.0
    assert rows[0]["value_ct"] == round(p.quarters[0].stored_value_eur_per_kwh * 100, 1)

    segs = segments(p, ivs)
    assert sum(s.quarters for s in segs) == len(p.quarters)
    assert segs[0].start == p.quarters[0].start and segs[-1].end == p.quarters[-1].start + (ivs[1].start - ivs[0].start)
    for a, b in zip(segs, segs[1:]):
        assert a.end == b.start and (a.mode, a.reason) != (b.mode, b.reason)
    total = sum(s.battery_kwh for s in segs)
    assert abs(total - sum(q.power_w for q in p.quarters) * 0.25 / 1000) < 1e-9
    charge = [s for s in segs if s.battery_kwh < -0.1]
    assert charge and charge[0].max_price_ct <= 18.0
    d = segs[0].to_dict()
    assert {"start", "end", "mode", "reason", "explanation", "avg_price_ct", "battery_kwh"} <= d.keys()
