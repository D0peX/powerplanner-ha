"""Quarter log for the dashboard: decisions, measured battery and grid power, blocks."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.shadow import ShadowLog

T0 = datetime(2026, 11, 30, 7, 0, tzinfo=timezone.utc)
Q = timedelta(minutes=15)


def _log() -> ShadowLog:
    log = ShadowLog()
    counters = [(100.0, 80.0), (100.0, 80.25), (100.0, 80.5), (100.0, 80.5)]
    plan = [("DISCHARGE", "DISCHARGE_PEAK", 1000), ("DISCHARGE", "DISCHARGE_PEAK", 1000),
            ("IDLE", "HOLD_FOR_LATER_PEAK", 0)]
    for i, (mode, reason, w) in enumerate(plan):
        t = T0 + i * Q
        log.close_quarter(*counters[i])
        log.open_quarter(t, mode, w, 0.40 + i / 100, reason=reason, dp_power_w=w * 0.9,
                         price_exp=0.40, value_eur=0.35, soc_kwh=2.0 - i * 0.25,
                         window="discharge" if w else None)
        for s in range(0, 900, 5):  # 1500 W household load, battery covers 1000 W
            log.add_grid_sample(t + timedelta(seconds=s), 500.0 if w else 1500.0)
    log.close_quarter(*counters[3])
    return log


def test_old_stored_entries_still_load():
    old = {"start": T0.isoformat(), "planned_mode": "IDLE", "planned_power_w": 0.0, "price_imp": 0.3,
           "actual_charge_kwh": 0.0, "actual_discharge_kwh": 0.0}
    h = ShadowLog(entries=[old]).history(T0)
    assert h[0]["reason"] is None and h[0]["power_w"] == 0.0 and h[0]["battery_w"] == 0
    assert h[0]["window"] is None
    old_dis = dict(old, planned_mode="DISCHARGE", planned_power_w=1000.0)
    assert ShadowLog(entries=[old_dis]).history(T0)[0]["window"] == "discharge"  # derived from mode


def test_history_has_decision_and_measured_power():
    h = _log().history(T0)
    assert [q["mode"] for q in h] == ["DISCHARGE", "DISCHARGE", "IDLE"]
    first = h[0]
    assert first["power_w"] == 900.0 and first["dispatch_w"] == 1000  # DP vs executed instruction
    assert first["price_ct"] == 40.0 and first["export_ct"] == 40.0 and first["value_ct"] == 35.0
    assert first["battery_w"] == 1000 and first["grid_w"] == 500 and first["load_w"] == 1500
    assert first["window"] == "discharge" and first["reason"] == "DISCHARGE_PEAK"
    assert h[2]["battery_w"] == 0 and h[2]["grid_w"] == 1500


def test_history_respects_since():
    assert [q["start"] for q in _log().history(T0 + Q)] == [(T0 + Q).isoformat(), (T0 + 2 * Q).isoformat()]


def test_grid_needs_half_a_quarter_of_samples_and_skips_gaps():
    log = ShadowLog()
    log.open_quarter(T0, "IDLE", 0, 0.3)
    log.add_grid_sample(T0, 800.0)
    log.add_grid_sample(T0 + timedelta(seconds=300), 800.0)  # gap > 120 s: not integrated
    for s in range(310, 700, 10):
        log.add_grid_sample(T0 + timedelta(seconds=s), 800.0)
    assert log.history(T0)[0]["grid_w"] is None  # 390 s sampled < 450 s
    for s in range(700, 900, 10):
        log.add_grid_sample(T0 + timedelta(seconds=s), 800.0)
    assert log.history(T0)[0]["grid_w"] == 800


def test_segments_merge_equal_mode_and_reason():
    segs = _log().segments(T0)
    assert len(segs) == 2
    d, idle = segs
    assert d["quarters"] == 2 and d["end"] == (T0 + 2 * Q).isoformat()
    assert d["planned_kwh"] == pytest.approx(0.45) and d["actual_kwh"] == pytest.approx(0.5)
    assert d["min_price_ct"] == 40.0 and d["max_price_ct"] == 41.0
    assert idle["reason"] == "HOLD_FOR_LATER_PEAK" and idle["actual_kwh"] == 0.0


def test_open_quarter_has_no_measured_battery_yet():
    log = ShadowLog()
    log.close_quarter(1.0, 1.0)
    log.open_quarter(T0, "IDLE", 0, 0.3)
    assert log.history(T0)[0]["battery_w"] is None
