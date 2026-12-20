"""Human-readable plan summary: per-quarter rows with prices, and merged blocks.

Pure Python, never import homeassistant. Feeds the plan sensor attributes, which a dashboard
card (docs/dashboard.md) turns into a chart and a table.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Sequence

from .models import QUARTER, QUARTER_H, Interval, Mode, Plan


@dataclass
class Segment:
    """Consecutive quarters with the same mode and reason."""

    start: datetime
    end: datetime
    mode: Mode
    reason: str
    explanation: str
    quarters: int
    battery_kwh: float  # AC, + = discharged, - = charged
    avg_price_ct: Optional[float]
    min_price_ct: Optional[float]
    max_price_ct: Optional[float]
    soc_start_kwh: float
    soc_end_kwh: float

    def to_dict(self) -> dict:
        return {
            "start": self.start.isoformat(), "end": self.end.isoformat(), "mode": self.mode.value,
            "reason": self.reason, "explanation": self.explanation, "quarters": self.quarters,
            "battery_kwh": round(self.battery_kwh, 2), "avg_price_ct": self.avg_price_ct,
            "min_price_ct": self.min_price_ct, "max_price_ct": self.max_price_ct,
            "soc_start_kwh": round(self.soc_start_kwh, 2), "soc_end_kwh": round(self.soc_end_kwh, 2),
        }


def _ct(x: float) -> float:
    return round(x * 100, 1)


def quarter_rows(plan: Plan, intervals: Sequence[Interval]) -> List[dict]:
    """One compact row per quarter, with the prices the planner saw."""
    by_start = {i.start: i for i in intervals}
    rows = []
    for q in plan.quarters:
        iv = by_start.get(q.start)
        rows.append({
            "start": q.start.isoformat(), "mode": q.mode.value, "power_w": round(q.power_w),
            "soc_end_kwh": round(q.soc_end_kwh, 2), "grid_kwh": round(q.grid_kwh, 3),
            "price_ct": None if iv is None else _ct(iv.p_imp),
            "export_ct": None if iv is None else _ct(iv.p_exp),
            "net_load_kwh": None if iv is None else round(iv.load_kwh - iv.pv_kwh, 3),
            "net_load_p10_kwh": None if iv is None or iv.net_p10_kwh is None else round(iv.net_p10_kwh, 3),
            "net_load_p90_kwh": None if iv is None or iv.net_p90_kwh is None else round(iv.net_p90_kwh, 3),
            "value_ct": _ct(q.stored_value_eur_per_kwh),
            "reason": q.reason,
            "margin_ct": None if q.margin_eur_per_kwh is None else _ct(q.margin_eur_per_kwh),
            "explanation": q.explanation,  # shown in the chart tooltip of that quarter
        })
    return rows


def segments(plan: Plan, intervals: Sequence[Interval]) -> List[Segment]:
    """Merge consecutive quarters with the same mode and reason into blocks."""
    by_start = {i.start: i for i in intervals}
    out: List[Segment] = []
    prices: List[float] = []

    def close() -> None:
        if out and prices:
            s = out[-1]
            s.avg_price_ct = _ct(sum(prices) / len(prices))
            s.min_price_ct, s.max_price_ct = _ct(min(prices)), _ct(max(prices))

    for q in plan.quarters:
        iv = by_start.get(q.start)
        e = q.power_w * QUARTER_H / 1000
        last = out[-1] if out else None
        if last is not None and last.mode == q.mode and last.reason == q.reason and last.end == q.start:
            last.end = q.start + QUARTER
            last.quarters += 1
            last.battery_kwh += e
            last.soc_end_kwh = q.soc_end_kwh
        else:
            close()
            prices = []
            out.append(Segment(start=q.start, end=q.start + QUARTER, mode=q.mode, reason=q.reason,
                               explanation=q.explanation, quarters=1, battery_kwh=e,
                               avg_price_ct=None, min_price_ct=None, max_price_ct=None,
                               soc_start_kwh=q.soc_start_kwh, soc_end_kwh=q.soc_end_kwh))
        if iv is not None:
            prices.append(iv.p_imp)
    close()
    return out
