from __future__ import annotations

from tools.ha_history import load_history, to_quarter_rows

CSV = """entity_id,state,last_changed
sensor.p1,1000,2026-11-18T08:00:00.000Z
sensor.p1,-400,2026-11-18T08:07:30.000Z
sensor.p1,200,2026-11-18T08:15:00.000Z
sensor.p1,200,2026-11-18T08:29:59.000Z
sensor.batt,-1500,2026-11-18T08:00:00.000Z
sensor.batt,1000,2026-11-18T08:15:00.000Z
sensor.price,0.30,2026-11-18T08:00:00.000Z
sensor.price,unavailable,2026-11-18T08:05:00.000Z
sensor.price,0.31,2026-11-18T08:15:17.000Z
number.unrelated,0.83,2026-11-25T17:49:58.000Z
"""


def test_integrates_stepwise_splits_sign_and_ignores_unrelated_end(tmp_path):
    f = tmp_path / "h.csv"
    f.write_text(CSV)
    hist, last = load_history(str(f))
    rows = to_quarter_rows(hist, last, "sensor.p1", "sensor.batt", "sensor.price")
    assert len(rows) == 1  # ends at the last required change (08:29:59 -> 08:15 boundary)
    r = rows[0]
    # 1000 W for 7.5 min = 0.125 kWh import; -400 W for 7.5 min = 0.05 kWh export (not netted).
    assert abs(r["grid_import_kwh"] - 0.125) < 1e-6
    assert abs(r["grid_export_kwh"] - 0.05) < 1e-6
    assert abs(r["batt_charge_kwh"] - 0.375) < 1e-6 and r["batt_discharge_kwh"] == 0
    assert r["p_imp_eur_kwh"] == 0.30  # 'unavailable' dropped, previous value holds


STATS_THEN_RAW = """entity_id,state,last_changed
sensor.p1,1000,2026-11-17T22:00:00.000Z
sensor.p1,2000,2026-11-17T23:00:00.000Z
sensor.p1,500,2026-11-18T00:00:00.100Z
sensor.p1,500,2026-11-18T00:10:00.100Z
sensor.p1,500,2026-11-18T00:29:00.100Z
sensor.batt,0,2026-11-17T22:00:00.000Z
sensor.price,0.30,2026-11-17T22:00:00.000Z
sensor.price,0.40,2026-11-17T23:00:00.000Z
sensor.t1,100.0,2026-11-17T22:00:00.000Z
sensor.t1,102.0,2026-11-17T23:00:00.000Z
sensor.t1,102.0,2026-11-18T00:00:00.100Z
sensor.t1,102.125,2026-11-18T00:15:00.100Z
sensor.e1,5.0,2026-11-17T22:00:00.000Z
"""


def test_hourly_statistics_semantics(tmp_path):
    """Stats rows: power/price = mean over the labelled hour; counters = state at its end."""
    f = tmp_path / "h.csv"
    f.write_text(STATS_THEN_RAW)
    hist, last = load_history(str(f))
    rows = to_quarter_rows(hist, last, "sensor.p1", "sensor.batt", "sensor.price",
                           imp=["sensor.t1"], exp=["sensor.e1"])
    by = {r["ts"][11:16]: r for r in rows}
    # Hour 23:00-24:00: counter 100 (end of 22h) -> 102 (end of 23h) = 2 kWh, spread evenly,
    # consistent with the 2000 W mean labelled 23:00.
    assert [round(by[t]["grid_import_kwh"], 3) for t in ("23:00", "23:15", "23:30", "23:45")] == [0.5] * 4
    assert by["23:00"]["p_imp_eur_kwh"] == 0.40 and by["23:00"]["source"] == "hourly_stats"
    assert by["00:00"]["source"] == "raw"
    assert abs(by["00:00"]["grid_import_kwh"] - 0.125) < 1e-3
