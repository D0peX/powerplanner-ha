"""Tariff profile: import/export price from the market price, with valid-from periods.

CLAUDE.md section 2b. All components are EUR/kWh excl. VAT unless stated. Numbers in
`NL_DEFAULT` come from a supplier example invoice (May 2026) and must be verified against a real
invoice; they are configurable, not truths.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass
from datetime import date, datetime
from typing import List, Sequence, Tuple
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class TariffPeriod:
    valid_from: date            # local date (inclusive)
    energy_tax: float           # EB, excl. VAT
    purchase_fee: float         # supplier fee on import, excl. VAT
    vat: float                  # e.g. 0.21
    netting: bool               # saldering: export worth the full import price
    export_fee: float = 0.0     # optional feed-in cost per exported kWh, excl. VAT
    export_vat: bool = True     # export credit reduces the VAT base (example invoice; verify)


class TariffProfile:
    def __init__(self, periods: Sequence[TariffPeriod], tz: str = "Europe/Amsterdam"):
        if not periods:
            raise ValueError("need at least one period")
        self.periods: List[TariffPeriod] = sorted(periods, key=lambda p: p.valid_from)
        self._starts = [p.valid_from for p in self.periods]
        self.tz = ZoneInfo(tz)

    def period_at(self, ts: datetime) -> TariffPeriod:
        d = ts.astimezone(self.tz).date()
        i = bisect.bisect_right(self._starts, d) - 1
        if i < 0:
            raise ValueError(f"no tariff period before {d}")
        return self.periods[i]

    def import_price(self, market: float, ts: datetime) -> float:
        p = self.period_at(ts)
        return (market + p.purchase_fee + p.energy_tax) * (1 + p.vat)

    def export_price(self, market: float, ts: datetime) -> float:
        p = self.period_at(ts)
        if p.netting:
            return self.import_price(market, ts)
        net = market - p.export_fee
        return net * (1 + p.vat) if p.export_vat else net

    def prices(self, market: float, ts: datetime) -> Tuple[float, float]:
        return self.import_price(market, ts), self.export_price(market, ts)

    def market_from_import(self, p_imp: float, ts: datetime) -> float:
        """Invert import_price: recover the market price from an all-in import price."""
        p = self.period_at(ts)
        return p_imp / (1 + p.vat) - p.purchase_fee - p.energy_tax


# Netherlands: saldering until 31 Dec 2026, market-price export from 1 Jan 2027.
# EB 2027 is not known yet; the 2026 value is reused (configurable).
NL_2026 = TariffPeriod(date(2026, 1, 1), energy_tax=0.0916, purchase_fee=0.0205, vat=0.21, netting=True)
NL_2027 = TariffPeriod(date(2027, 1, 1), energy_tax=0.0916, purchase_fee=0.0205, vat=0.21, netting=False)
NL_DEFAULT = TariffProfile([NL_2026, NL_2027])


def nl_profile(energy_tax: float = 0.0916, purchase_fee: float = 0.0205, vat: float = 0.21,
               export_vat: bool = True, export_fee: float = 0.0, netting_until_2027: bool = True,
               tz: str = "Europe/Amsterdam") -> TariffProfile:
    """NL profile from user components (EUR/kWh excl. VAT).

    netting_until_2027=True: saldering until 31 Dec 2026, market-price export from 1 Jan 2027.
    False: no netting at all (simulate the 2027 rules today).
    """
    no_net = TariffPeriod(date(2027, 1, 1) if netting_until_2027 else date(2000, 1, 1), energy_tax,
                          purchase_fee, vat, netting=False, export_fee=export_fee, export_vat=export_vat)
    if not netting_until_2027:
        return TariffProfile([no_net], tz)
    net = TariffPeriod(date(2000, 1, 1), energy_tax, purchase_fee, vat, netting=True)
    return TariffProfile([net, no_net], tz)
