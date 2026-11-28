"""Shadow log: what the plan wanted per quarter versus what the battery actually did.

Pure Python. The HA layer feeds the battery's lifetime counters at each quarter boundary.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import List, Optional


@dataclass
class ShadowEntry:
    start: str                    # ISO UTC quarter start
    planned_mode: str
    planned_power_w: float        # + = discharge
    price_imp: float
    actual_charge_kwh: Optional[float] = None
    actual_discharge_kwh: Optional[float] = None

    @property
    def planned_kwh(self) -> float:
        return self.planned_power_w / 1000 * 0.25

    @property
    def actual_net_kwh(self) -> Optional[float]:
        if self.actual_charge_kwh is None or self.actual_discharge_kwh is None:
            return None
        return self.actual_discharge_kwh - self.actual_charge_kwh


class ShadowLog:
    """Ring buffer of quarters (default 7 days)."""

    def __init__(self, max_entries: int = 7 * 96, entries: Optional[List[dict]] = None):
        self.max_entries = max_entries
        self.entries: List[ShadowEntry] = [ShadowEntry(**e) for e in (entries or [])]
        self._counters: Optional[tuple] = None  # (charge_total, discharge_total) at last boundary

    def open_quarter(self, start: datetime, mode: str, power_w: float, price_imp: float) -> None:
        iso = start.isoformat()
        if self.entries and self.entries[-1].start == iso:
            return
        self.entries.append(ShadowEntry(iso, mode, round(power_w, 1), round(price_imp, 5)))
        del self.entries[:-self.max_entries]

    def close_quarter(self, charge_total: Optional[float], discharge_total: Optional[float]) -> None:
        """Called at a boundary, before open_quarter: fill the previous quarter's actuals."""
        if charge_total is None or discharge_total is None:
            self._counters = None
            return
        if self._counters is not None and self.entries and self.entries[-1].actual_charge_kwh is None:
            c0, d0 = self._counters
            self.entries[-1].actual_charge_kwh = round(max(charge_total - c0, 0.0), 4)
            self.entries[-1].actual_discharge_kwh = round(max(discharge_total - d0, 0.0), 4)
        self._counters = (charge_total, discharge_total)

    def summary(self) -> dict:
        done = [e for e in self.entries if e.actual_net_kwh is not None]
        agree = sum(1 for e in done if (abs(e.planned_kwh) < 0.01) == (abs(e.actual_net_kwh) < 0.01)
                    and (e.planned_kwh * e.actual_net_kwh >= 0))
        return {
            "quarters": len(done),
            "direction_agreement": round(agree / len(done), 3) if done else None,
            "planned_discharge_kwh": round(sum(max(e.planned_kwh, 0) for e in done), 3),
            "actual_discharge_kwh": round(sum(e.actual_discharge_kwh for e in done), 3),
            "planned_charge_kwh": round(sum(max(-e.planned_kwh, 0) for e in done), 3),
            "actual_charge_kwh": round(sum(e.actual_charge_kwh for e in done), 3),
        }

    def to_list(self) -> List[dict]:
        return [asdict(e) for e in self.entries]
