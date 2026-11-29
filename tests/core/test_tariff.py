from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from conftest import reference_battery

from core.models import QUARTER, Interval, Mode
from core.planner import plan
from core.tariff import NL_2026, NL_2027, NL_DEFAULT, TariffProfile

UTC = timezone.utc


def test_invoice_example_import_price():
    # Tibber example invoice (May 2026 rates): 8.18 market + 2.05 fee + 9.16 EB = 19.39 excl. VAT.
    ts = datetime(2026, 5, 1, 12, tzinfo=UTC)
    assert NL_DEFAULT.import_price(0.0818, ts) == pytest.approx(0.1939 * 1.21, abs=2e-5)


def test_saldering_until_2026_market_export_from_2027():
    t26, t27 = datetime(2026, 7, 1, 12, tzinfo=UTC), datetime(2027, 7, 1, 12, tzinfo=UTC)
    assert NL_DEFAULT.export_price(0.05, t26) == NL_DEFAULT.import_price(0.05, t26)
    assert NL_DEFAULT.export_price(0.05, t27) == pytest.approx(0.05 * 1.21)
    assert NL_DEFAULT.export_price(-0.10, t27) < 0  # negative market: exporting costs money


def test_switch_uses_local_date():
    # 31 Dec 2026 23:30 UTC is already 1 Jan 2027 local time.
    assert NL_DEFAULT.period_at(datetime(2026, 12, 31, 23, 30, tzinfo=UTC)) is NL_2027


def test_market_roundtrip_and_flags():
    ts = datetime(2027, 3, 1, tzinfo=UTC)
    assert NL_DEFAULT.market_from_import(NL_DEFAULT.import_price(0.07, ts), ts) == pytest.approx(0.07)
    prof = TariffProfile([NL_2027.__class__(NL_2027.valid_from, 0.0916, 0.0205, 0.21, False,
                                            export_fee=0.01, export_vat=False)])
    assert prof.export_price(0.05, ts) == pytest.approx(0.04)


# 20. Tariff switch inside one horizon: PV surplus on 31 Dec is worth storing only after the switch.
def test_20_switch_inside_horizon_changes_decision():
    bat = reference_battery()
    start = datetime(2026, 12, 31, 22, 0, tzinfo=UTC)  # 23:00 local, switch at 23:00 UTC
    n = 16
    ivs = []
    for i in range(n):
        ts = start + i * QUARTER
        market = 0.05  # same market price: only the tariff switch differs
        p_imp, p_exp = NL_DEFAULT.prices(market, ts)
        pv = 0.6 if i < 8 else 0.0  # synthetic: surplus before and after the switch moment
        ivs.append(Interval(ts, p_imp, p_exp, load_kwh=0.1 if i < 8 else 0.4, pv_kwh=pv))
    assert ivs[3].p_exp == ivs[3].p_imp            # 2026: saldering
    assert ivs[5].p_exp < ivs[5].p_imp - 0.10      # 2027 local date: market export
    p = plan(ivs, bat, soc_kwh=bat.e_min)
    assert p.quarters[3].mode == Mode.IDLE          # netting: storing only loses efficiency
    assert p.quarters[5].mode == Mode.ABSORB_PV     # after switch: store instead of export
    assert timedelta(minutes=15) == QUARTER


def test_energy_tax_per_year_and_2027_export_is_market_plus_vat():
    from datetime import datetime, timezone
    from core.tariff import EB_2026, EB_2027, nl_profile
    p = nl_profile()
    t26, t27 = datetime(2026, 6, 1, 12, tzinfo=timezone.utc), datetime(2027, 6, 1, 12, tzinfo=timezone.utc)
    assert abs(p.import_price(0.0818, t26) - (0.0818 + 0.0205 + EB_2026) * 1.21) < 1e-12
    assert abs(p.import_price(0.0818, t27) - (0.0818 + 0.0205 + EB_2027) * 1.21) < 1e-12
    # Tibber example invoice: 145.81 kWh x 3.29 ct = EUR 4.79 credit excl. VAT, VAT on the net subtotal
    assert abs(p.export_price(0.0329, t27) - 0.0329 * 1.21) < 1e-12
    assert p.export_price(0.0329, t26) == p.import_price(0.0329, t26)  # netting in 2026
    sim = nl_profile(netting_until_2027=False)  # 2027 rules now, 2026 tax until year end
    assert abs(sim.market_from_import(sim.import_price(0.05, t26), t26) - 0.05) < 1e-12
    assert abs(sim.export_price(0.05, t26) - 0.05 * 1.21) < 1e-12
