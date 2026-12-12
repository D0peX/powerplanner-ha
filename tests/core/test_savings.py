"""Realised savings per quarter and per day (core/savings.py) and grid registers in the quarter log."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.models import BatterySpec
from core.savings import day_summary, merge_days, quarter_money
from core.shadow import ShadowEntry, ShadowLog

T0 = datetime(2026, 12, 2, 23, 0, tzinfo=timezone.utc)  # 3 Dec 00:00 local (UTC+1)
Q = timedelta(minutes=15)
BAT = BatterySpec(5.12, 0.12, 1.0, 1500, 1000, 0.87, 0.04)


def _entry(i: int, price: float, imp: float, exp: float, ch: float, dis: float, soc: float = 2.0,
           p_exp: float | None = None) -> ShadowEntry:
    return ShadowEntry((T0 + i * Q).isoformat(), "IDLE", 0.0, price, actual_charge_kwh=ch,
                       actual_discharge_kwh=dis, price_exp=price if p_exp is None else p_exp,
                       soc_kwh=soc, grid_import_kwh=imp, grid_export_kwh=exp)


def test_quarter_discharge_saves_avoided_import_minus_wear():
    # House uses 0.5 kWh, battery delivers 0.25 kWh: the meter sees 0.25 kWh import.
    m = quarter_money(_entry(0, 1.20, 0.25, 0.0, 0.0, 0.25))
    assert m.net_load_kwh == pytest.approx(0.5)
    assert m.baseline_eur == pytest.approx(0.60) and m.actual_eur == pytest.approx(0.30)
    day = day_summary([_entry(0, 1.20, 0.25, 0.0, 0.0, 0.25)], T0, T0 + Q, 0.04)
    assert day["saving_eur"] == pytest.approx(0.30 - 0.01)


def test_charging_costs_import_price_and_pv_charge_costs_export_price():
    grid = quarter_money(_entry(0, 0.40, 0.875, 0.0, 0.375, 0.0))  # 0.5 kWh house + 0.375 charge
    assert grid.baseline_eur - grid.actual_eur == pytest.approx(-0.375 * 0.40)
    assert grid.charge_price == 0.40
    pv = quarter_money(_entry(0, 0.25, 0.0, 0.1, 0.3, 0.0, p_exp=0.03))  # surplus 0.4, 0.3 stored
    assert pv.net_load_kwh == pytest.approx(-0.4)
    assert pv.charge_price == 0.03
    assert pv.baseline_eur - pv.actual_eur == pytest.approx(-0.3 * 0.03)  # export income forgone


def test_registers_preferred_p1_samples_only_when_almost_complete():
    e = ShadowEntry(T0.isoformat(), "IDLE", 0.0, 0.5, actual_charge_kwh=0.0, actual_discharge_kwh=0.0,
                    grid_kwh=0.2, grid_s=600.0)
    assert quarter_money(e) is None  # 600 s < 90 % of the quarter, no registers
    e.grid_s = 880.0
    m = quarter_money(e)
    assert m.source == "p1 samples" and m.grid_import_kwh == pytest.approx(0.2 * 900 / 880)
    e.grid_import_kwh, e.grid_export_kwh = 0.21, 0.0
    assert quarter_money(e).source == "registers"
    e.actual_charge_kwh = None
    assert quarter_money(e) is None  # battery counters missing: no result rather than a guess


def test_day_summary_counts_missing_quarters_and_averages():
    rows = [_entry(0, 0.40, 0.875, 0.0, 0.375, 0.0, soc=1.0),
            _entry(1, 1.10, 0.25, 0.0, 0.0, 0.25, soc=1.33)]
    d = day_summary(rows, T0, T0 + timedelta(days=1), 0.04, battery=BAT, soc_end_kwh=1.1)
    assert d["date"] == "2026-12-02"  # dates follow the start's tz; the HA layer passes local time
    assert d["quarters"] == 2 and d["missing"] == 94
    assert d["avg_charge_ct"] == 40.0 and d["avg_discharge_ct"] == 110.0
    assert d["hindsight_eur"] is None  # incomplete day: no hindsight comparison


def _day(discharge_evening: bool):
    """A complete day: cheap night (30 ct), dear evening (100 ct), 0.5 kWh load per quarter."""
    rows, soc = [], 0.6144
    for i in range(96):
        price = 1.00 if 68 <= i < 84 else 0.30
        ch = 0.25 if (discharge_evening and 8 <= i < 26) else 0.0
        dis = 0.233 if (discharge_evening and 68 <= i < 84) else 0.0
        rows.append(_entry(i, price, 0.5 + ch - dis, 0.0, ch, dis, soc=soc))
        soc += ch * 0.933 - dis / 0.933
    return rows, soc


def test_hindsight_score_for_good_and_idle_days():
    good, soc_end = _day(True)
    d = day_summary(good, T0, T0 + timedelta(days=1), 0.04, battery=BAT, soc_end_kwh=soc_end)
    assert d["saving_eur"] > 1.5 and d["hindsight_eur"] >= d["saving_adjusted_eur"] * 0.9
    assert 85 <= d["score_pct"] <= 105
    idle, soc_end = _day(False)
    d = day_summary(idle, T0, T0 + timedelta(days=1), 0.04, battery=BAT, soc_end_kwh=soc_end)
    assert d["saving_eur"] == pytest.approx(0.0) and d["score_pct"] == 0


def test_merge_keeps_the_version_with_more_data():
    a = {"date": "2026-12-03", "quarters": 96, "saving_eur": 3.0}
    b = {"date": "2026-12-03", "quarters": 40, "saving_eur": 1.0}  # shadow log already purged
    c = {"date": "2026-12-04", "quarters": 10, "saving_eur": 0.2}
    out = merge_days([a], [b, c])
    assert [d["saving_eur"] for d in out] == [3.0, 0.2]
    assert len(merge_days([{"date": f"2026-01-{i:02d}", "quarters": 1} for i in range(1, 30)], [], keep=5)) == 5


def test_shadow_log_records_grid_registers_and_never_guesses():
    log = ShadowLog()
    log.close_quarter(10.0, 5.0, 1000.0, 200.0)
    log.open_quarter(T0, "IDLE", 0, 0.4)
    log.close_quarter(10.0, 5.25, 1000.25, 200.0)
    log.open_quarter(T0 + Q, "IDLE", 0, 0.4)
    assert (log.entries[0].grid_import_kwh, log.entries[0].grid_export_kwh) == (0.25, 0.0)
    log.close_quarter(10.0, 5.25, None, None)  # meter unavailable at the boundary
    log.open_quarter(T0 + 2 * Q, "IDLE", 0, 0.4)
    log.close_quarter(10.0, 5.25, 1000.75, 200.0)
    assert log.entries[1].grid_import_kwh is None  # unknown, not zero
    assert log.entries[2].grid_import_kwh is None  # no valid start reading for quarter 3 either
    assert ShadowLog(entries=log.to_list()).entries[0].grid_import_kwh == 0.25  # survives storage


def test_restart_inside_a_quarter_still_closes_it():
    """6, 9 and 11 Dec 2026: every HA restart lost the quarter it happened in."""
    log = ShadowLog()
    log.close_quarter(10.0, 5.0, 1000.0, 200.0)
    log.open_quarter(T0, "IDLE", 0, 0.4)
    stored = {"entries": log.to_list(), "counters": log.counters_state()}  # saved on HA stop
    restarted = ShadowLog(entries=stored["entries"], counters=stored["counters"])
    restarted.close_quarter(10.5, 5.0, 1000.6, 200.0)  # next boundary after the restart
    restarted.open_quarter(T0 + Q, "IDLE", 0, 0.4)
    e = restarted.entries[0]
    assert (e.actual_charge_kwh, e.grid_import_kwh) == (0.5, pytest.approx(0.6))
    # A snapshot that belongs to another quarter is not used (unknown, not a wrong number).
    stale = ShadowLog(entries=stored["entries"], counters={**stored["counters"], "at": (T0 - Q).isoformat()})
    stale.close_quarter(10.5, 5.0, 1000.6, 200.0)
    assert stale.entries[0].actual_charge_kwh is None
