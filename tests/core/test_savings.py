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


def test_inventory_books_energy_on_the_day_it_is_used():
    """11-12 Dec 2026: 2 kWh bought at 30 ct on Friday, used on Saturday at 40 ct. Friday showed
    -EUR 0.60 + what was used; with inventory accounting the cost moves to Saturday."""
    eta_c = 0.88 ** 0.5
    log = ShadowLog()
    fri, sat = T0, T0 + timedelta(days=1)
    soc = 1.0
    log.close_quarter(10.0, 5.0, 1000.0, 200.0, soc_end_kwh=soc, eta_c=eta_c)
    # Friday night: charge 2 kWh (AC) on top of 0.5 kWh house load.
    log.open_quarter(fri, "CHARGE_GRID", -8000, 0.30, price_exp=0.30, soc_kwh=soc)
    soc += 2.0 * eta_c
    log.close_quarter(12.0, 5.0, 1002.5, 200.0, soc_end_kwh=soc, eta_c=eta_c)
    # Saturday evening: discharge everything that was added (2 x 0.88 = 1.76 kWh AC) into a 2 kWh load.
    log.open_quarter(sat, "DISCHARGE", 7040, 0.40, price_exp=0.40, soc_kwh=soc)
    soc -= 1.76 / (0.88 ** 0.5)
    log.close_quarter(12.0, 6.76, 1002.74, 200.0, soc_end_kwh=soc, eta_c=eta_c)
    log.open_quarter(sat + Q, "IDLE", 0, 0.40, soc_kwh=soc)
    d_fri = day_summary(log.entries, fri, fri + timedelta(days=1), 0.0)
    d_sat = day_summary(log.entries, sat, sat + timedelta(days=1), 0.0)
    assert d_fri["cash_saving_eur"] == pytest.approx(-0.60)
    assert d_fri["saving_eur"] == pytest.approx(0.0, abs=1e-3)  # bought for later: no loss yet
    # Saturday: avoided 1.76 kWh at 40 ct, minus the 2 kWh x 30 ct the stored energy cost.
    assert d_sat["cash_saving_eur"] == pytest.approx(1.76 * 0.40)
    assert d_sat["saving_eur"] == pytest.approx(1.76 * 0.40 - 0.60, abs=1e-3)
    assert d_fri["saving_eur"] + d_sat["saving_eur"] == pytest.approx(
        d_fri["cash_saving_eur"] + d_sat["cash_saving_eur"], abs=1e-3)  # same total once used
    assert d_sat["inventory_quarters"] == 1


def test_inventory_keeps_the_pool_through_unknown_soc_and_survives_storage():
    log = ShadowLog()
    log.close_quarter(10.0, 5.0, soc_end_kwh=2.0)
    log.open_quarter(T0, "IDLE", 0, 0.30, soc_kwh=2.0)
    log.close_quarter(10.0, 5.0, soc_end_kwh=1.99)  # standby drain: 0.01 kWh expensed
    assert log.entries[0].cogs_eur == pytest.approx(0.01 * 0.30 / 0.93, abs=1e-5)
    assert log.entries[0].charge_cost_eur == 0.0  # new install: stored energy not credited
    again = ShadowLog(entries=log.to_list(), counters=log.counters_state())
    assert again.inventory.energy_kwh == 1.99
    pool = log.inventory.pool_eur
    log.open_quarter(T0 + Q, "IDLE", 0, 0.30, soc_kwh=None)
    log.close_quarter(10.0, 5.0, soc_end_kwh=1.98)
    assert log.entries[1].cogs_eur is None and log.inventory.pool_eur == pool  # kept, not revalued


def test_upgrade_credits_energy_already_paid_on_the_cash_basis():
    """13-14 Dec 2026: charged at 26 ct before the update, the pool started after it at ~32 ct and
    the energy was expensed again on the 14th (EUR -0.70 in total)."""
    eta_c = 0.93
    log = ShadowLog()
    log.close_quarter(10.0, 5.0, 1000.0, 200.0)  # old version: no SOC passed, cash basis only
    log.open_quarter(T0, "CHARGE_GRID", -8000, 0.26, price_exp=0.26, soc_kwh=0.7)
    log.close_quarter(12.0, 5.0, 1002.0, 200.0)
    log.open_quarter(T0 + Q, "IDLE", 0, 0.32, price_exp=0.32, soc_kwh=0.7 + 2.0 * eta_c)
    soc = 0.7 + 2.0 * eta_c
    log.close_quarter(12.0, 5.0, 1002.0, 200.0, soc_end_kwh=soc, eta_c=eta_c)  # first booked quarter
    log.open_quarter(T0 + 2 * Q, "DISCHARGE", 7000, 0.43, price_exp=0.43, soc_kwh=soc)
    log.close_quarter(12.0, 6.86, 1002.0, 200.0, soc_end_kwh=soc - 1.86 / eta_c, eta_c=eta_c)
    first = log.entries[1]
    assert first.charge_cost_eur == pytest.approx(soc * 0.32 / eta_c)  # credited at the anchor
    d = day_summary(log.entries, T0, T0 + timedelta(days=1), 0.0)
    # What is left in the battery (0.7 kWh) is an asset at cost; nothing is counted twice.
    left = log.inventory.pool_eur
    assert d["saving_eur"] == pytest.approx(d["cash_saving_eur"] + left, abs=1e-3)


def test_energy_lost_while_untracked_is_written_off_gain_is_not_credited():
    log = ShadowLog()
    log.close_quarter(10.0, 5.0, soc_end_kwh=3.0)
    log.open_quarter(T0, "IDLE", 0, 0.30, soc_kwh=3.0)
    log.close_quarter(10.0, 5.0, soc_end_kwh=3.0)
    pool = log.inventory.pool_eur
    log.open_quarter(T0 + Q, "IDLE", 0, 0.40, soc_kwh=2.0)  # 1 kWh left while not tracked
    log.close_quarter(10.0, 5.0, soc_end_kwh=2.0)
    assert log.entries[1].cogs_eur == pytest.approx(pool / 3.0, abs=1e-5)
    assert log.inventory.pool_eur == pytest.approx(pool * 2.0 / 3.0)  # average cost kept
    log.open_quarter(T0 + 2 * Q, "IDLE", 0, 0.40, soc_kwh=3.0)  # 1 kWh appeared
    log.close_quarter(10.0, 5.0, soc_end_kwh=3.0)
    assert log.entries[2].charge_cost_eur == 0.0 and log.entries[2].cogs_eur == 0.0
    assert log.inventory.pool_eur == pytest.approx(pool * 2.0 / 3.0 + 0.40 / 0.93)


def test_booked_sum_equals_the_pool():
    """Invariant: sum(charged - left) over booked quarters = pool (nothing twice, nothing lost)."""
    log = ShadowLog()
    log.close_quarter(10.0, 5.0, 1000.0, 200.0, soc_end_kwh=1.0)
    soc, c, d, imp = 1.0, 10.0, 5.0, 1000.0
    steps = [(0.5, 0.0, 0.25), (0.0, 0.3, 0.40), (None, 0.0, 0.30), (0.4, 0.0, 0.28), (0.0, 0.6, 0.45)]
    for i, (ch, dis, price) in enumerate(steps):
        log.open_quarter(T0 + i * Q, "IDLE", 0, price, price_exp=price, soc_kwh=None if ch is None else soc)
        ch = ch or 0.0
        soc = soc + ch * 0.93 - dis / 0.93 - 0.002
        c, d, imp = c + ch, d + dis, imp + ch + 0.1
        log.close_quarter(c, d, imp, 200.0, soc_end_kwh=soc)
    booked = sum(e.charge_cost_eur - e.cogs_eur for e in log.entries if e.cogs_eur is not None)
    assert booked == pytest.approx(log.inventory.pool_eur - 1.0 * 0.25 / 0.93, abs=1e-4)
