"""Economic helpers: wear, round-trip margin, cost basis of stored energy."""

from __future__ import annotations

from dataclasses import dataclass


def wear_from_purchase(purchase_price_eur: float, warranty_cycles: float, capacity_kwh: float,
                       depth_of_discharge: float = 1.0, eta_d: float = 1.0) -> float:
    """Wear per AC kWh discharged.

    = purchase_price / (warranty_cycles x capacity x depth_of_discharge x eta_d), i.e. the
    purchase price spread over all AC kWh the warranty cycles deliver. This is an upper bound
    when calendar ageing ends the battery's life before the cycles are used up.
    """
    if warranty_cycles <= 0 or capacity_kwh <= 0 or not 0 < depth_of_discharge <= 1 or not 0 < eta_d <= 1:
        raise ValueError("need cycles > 0, capacity > 0, 0 < DoD <= 1, 0 < eta_d <= 1")
    return purchase_price_eur / (warranty_cycles * capacity_kwh * depth_of_discharge * eta_d)


def round_trip_margin(p_charge: float, p_discharge: float, eta_rt: float, wear: float) -> float:
    """Margin per delivered kWh: p_discharge - p_charge / eta_rt - wear (EUR/kWh)."""
    return p_discharge - p_charge / eta_rt - wear


@dataclass
class StoredCostTracker:
    """Backward-looking cost basis of the usable energy in the battery.

    Weighted average, per **deliverable** kWh. Used for explanation and reporting only;
    it is a sunk cost and must never drive the dispatch decision (CLAUDE.md section 2).
    energy_dc_kwh is usable energy above the floor (DC side).
    """

    eta_c: float
    eta_d: float
    energy_dc_kwh: float = 0.0
    cost_eur: float = 0.0

    @classmethod
    def with_initial(cls, eta_rt: float, energy_dc_kwh: float, eur_per_deliverable_kwh: float) -> "StoredCostTracker":
        eta = eta_rt ** 0.5
        return cls(eta, eta, energy_dc_kwh, energy_dc_kwh * eta * eur_per_deliverable_kwh)

    def charge(self, ac_kwh: float, price_eur_per_kwh: float) -> None:
        if ac_kwh <= 0:
            return
        self.energy_dc_kwh += ac_kwh * self.eta_c
        self.cost_eur += ac_kwh * price_eur_per_kwh

    def discharge(self, ac_kwh: float) -> None:
        if ac_kwh <= 0 or self.energy_dc_kwh <= 0:
            return
        dc = min(ac_kwh / self.eta_d, self.energy_dc_kwh)
        self.cost_eur *= 1 - dc / self.energy_dc_kwh
        self.energy_dc_kwh -= dc

    @property
    def deliverable_kwh(self) -> float:
        return self.energy_dc_kwh * self.eta_d

    @property
    def eur_per_deliverable_kwh(self) -> float:
        if self.deliverable_kwh <= 1e-9:
            return 0.0
        return self.cost_eur / self.deliverable_kwh
