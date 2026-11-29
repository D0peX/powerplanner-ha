from __future__ import annotations

from datetime import date, timedelta

from core.temperature import fit_degree_days, hdd


def _days(slope, noise=0.0, n=28):
    out = []
    for i in range(n):
        dd = 4 + (i % 7)  # 4..10 degree days
        out.append((date(2026, 1, 1) + timedelta(days=i), 5 + slope * dd + (noise if i % 2 else -noise), dd))
    return out


def test_hdd():
    assert hdd(20) == 0 and hdd(6) == 10


def test_fit_heat_pump_household():
    f = fit_degree_days(_days(2.7, noise=1.0))
    assert f is not None and abs(f.slope_kwh_per_dd - 2.7) < 0.2 and f.r2 > 0.8
    # 3 degrees colder than the profile window: +2.7 x 3 / 24 kWh in that hour
    assert abs(f.hourly_correction_kwh(10, 7) - f.slope_kwh_per_dd * 3 / 24) < 1e-12


def test_gas_household_or_summer_gives_no_fit():
    assert fit_degree_days(_days(0.0, noise=2.0)) is None          # no relation
    assert fit_degree_days(_days(-1.0)) is None                    # negative slope (PV in warm weather)
    assert fit_degree_days(_days(2.7, n=10)) is None               # too few days
    flat = [(d, y, 0.0) for d, y, _ in _days(2.7)]                 # no temperature spread (summer)
    assert fit_degree_days(flat) is None
