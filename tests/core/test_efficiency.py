"""Round-trip efficiency from counters + SOC + standby drain."""

from __future__ import annotations

import pytest

from core.efficiency import measure_eta_rt


def test_reference_lifetime_numbers():
    # 194.01 kWh in, 164.96 kWh out, ~25.5 days, SOC 30 -> 38.1 %, 7.2 W drain.
    est = measure_eta_rt(194.01, 164.96, 0.30 * 5.12, 0.381 * 5.12, 25.5 * 24, 7.2, 1.5, 0.0512)
    assert est.usable and est.eta_rt == pytest.approx(0.873, abs=0.002)
    assert est.lo < est.eta_rt < est.hi and est.hi - est.lo < 0.02
    # Without the drain the same numbers give the lumped value (consistent with standby_w = 0).
    assert measure_eta_rt(194.01, 164.96, 1.536, 1.951, 612, 0.0).eta_rt == pytest.approx(0.852, abs=0.002)


def test_recovers_a_known_efficiency_from_a_synthetic_window():
    e = 0.88 ** 0.5
    ch, dis, hours, drain_w = 30.0, 24.0, 240.0, 7.0
    end = 2.0 + ch * e - dis / e - drain_w * hours / 1000
    est = measure_eta_rt(ch, dis, 2.0, end, hours, drain_w, 1.5, 0.005)
    assert est.usable and est.eta_rt == pytest.approx(0.88, abs=1e-9)


def test_too_little_throughput_is_not_usable():
    est = measure_eta_rt(3.0, 2.0, 2.0, 2.2, 24, 7.2, 1.5, 0.005)
    assert est is not None and not est.usable and "needs" in est.note


def test_uncertain_window_is_not_usable():
    # 10 kWh through, but 1 % SOC resolution and a long window with an uncertain drain.
    est = measure_eta_rt(10.0, 7.5, 2.0, 2.0, 240, 7.0, 5.0, 0.0512)
    assert not est.usable and "uncertain" in est.note


def test_implausible_value_is_rejected():
    est = measure_eta_rt(10.0, 9.9, 2.0, 4.0, 24)
    assert not est.usable and "implausible" in est.note
