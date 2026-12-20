"""Quarter log: what the plan wanted per quarter versus what the battery actually did.

Pure Python. The HA layer opens a quarter with the decision (mode, reason, prices, stored
value, SOC), feeds grid-meter samples during the quarter and the battery's lifetime counters at
each boundary. `history()` and `segments()` give the dashboard the past next to the plan.
Fields added after v0.4.3 are optional so stored logs from older versions still load.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from .savings import Inventory

QUARTER_S = 900.0
MAX_SAMPLE_GAP_S = 120.0  # a longer meter silence is not integrated (unknown, not zero)


@dataclass
class ShadowEntry:
    start: str                    # ISO UTC quarter start
    planned_mode: str
    planned_power_w: float        # + = discharge
    price_imp: float
    actual_charge_kwh: Optional[float] = None
    actual_discharge_kwh: Optional[float] = None
    reason: Optional[str] = None
    dp_power_w: Optional[float] = None    # the DP's power for the quarter (before windows)
    price_exp: Optional[float] = None
    value_eur: Optional[float] = None     # stored value after the quarter, EUR/kWh
    soc_kwh: Optional[float] = None       # at quarter start
    window: Optional[str] = None          # "discharge" | "absorb" | None
    grid_kwh: Optional[float] = None      # measured net grid energy (+ import) over grid_s
    grid_s: float = 0.0
    grid_import_kwh: Optional[float] = None  # meter import register delta over the quarter
    grid_export_kwh: Optional[float] = None  # meter export register delta over the quarter
    charge_cost_eur: Optional[float] = None  # inventory: what the energy charged cost (core/savings.py)
    cogs_eur: Optional[float] = None         # inventory: cost of the stored energy that left
    forecast_load_kwh: Optional[float] = None  # planner input at plan time: load (profile) ...
    forecast_pv_kwh: Optional[float] = None    # ... and PV forecast; net forecast = load - pv

    @property
    def planned_kwh(self) -> float:
        """What the plan expected this quarter: the DP's energy, not the executor's cap.

        In a discharge window the instruction is "up to max_discharge_w" and an idle quarter may
        carry "absorb surplus up to max_charge_w"; counting those caps as planned made the agreement
        look 20 % short (Dec 2026) while the battery did what was planned.
        """
        w = self.dp_power_w if self.dp_power_w is not None else self.planned_power_w
        return w / 1000 * 0.25

    @property
    def actual_net_kwh(self) -> Optional[float]:
        if self.actual_charge_kwh is None or self.actual_discharge_kwh is None:
            return None
        return self.actual_discharge_kwh - self.actual_charge_kwh


FORECAST_BANDS = [("night 0-6", 0, 6), ("morning 6-10", 6, 10), ("day 10-16", 10, 16),
                  ("evening 16-22", 16, 22), ("late 22-24", 22, 24)]


def _forecast_net_w(e: ShadowEntry) -> Optional[float]:
    if e.forecast_load_kwh is None:
        return None
    return round((e.forecast_load_kwh - (e.forecast_pv_kwh or 0.0)) * 4000)


def _measured_net_w(e: ShadowEntry, bw: Optional[float], gw: Optional[float]) -> Optional[float]:
    """Measured net load (load - PV) in W: registers + battery counters, else P1 samples + battery."""
    if e.actual_net_kwh is None:
        return None
    if e.grid_import_kwh is not None and e.grid_export_kwh is not None:
        return round((e.grid_import_kwh - e.grid_export_kwh + e.actual_net_kwh) * 4000)
    if gw is None and e.grid_kwh is not None and e.grid_s >= QUARTER_S / 2:
        gw = round(e.grid_kwh / e.grid_s * 3.6e6)
    if bw is None:
        bw = round(e.actual_net_kwh / 0.25 * 1000)
    return None if gw is None else gw + bw


class ShadowLog:
    """Ring buffer of quarters (default 7 days)."""

    def __init__(self, max_entries: int = 7 * 96, entries: Optional[List[dict]] = None,
                 counters: Optional[dict] = None):
        self.max_entries = max_entries
        self.entries: List[ShadowEntry] = [ShadowEntry(**e) for e in (entries or [])]
        self._counters: Optional[tuple] = None  # (charge_total, discharge_total) at last boundary
        self._grid_counters: Optional[tuple] = None  # (import_total, export_total) at last boundary
        # Counter readings survive a restart only for the quarter they were taken at: then that
        # quarter can still be closed at the next boundary (it used to be lost on every restart).
        inv = (counters or {}).get("inventory") or {}
        self.inventory = Inventory(inv.get("pool_eur"), inv.get("energy_kwh"))
        last = self.entries[-1] if self.entries else None
        if counters and last is not None and counters.get("at") == last.start:
            if counters.get("battery") and last.actual_charge_kwh is None:
                self._counters = tuple(counters["battery"])
            if counters.get("grid") and last.grid_import_kwh is None:
                self._grid_counters = tuple(counters["grid"])
        self._grid_prev: Optional[tuple] = None  # (time, W) of the last grid sample

    def open_quarter(self, start: datetime, mode: str, power_w: float, price_imp: float, *,
                     reason: Optional[str] = None, dp_power_w: Optional[float] = None,
                     price_exp: Optional[float] = None, value_eur: Optional[float] = None,
                     soc_kwh: Optional[float] = None, window: Optional[str] = None,
                     forecast_load_kwh: Optional[float] = None,
                     forecast_pv_kwh: Optional[float] = None) -> None:
        iso = start.isoformat()
        if self.entries and self.entries[-1].start == iso:
            return
        r = (lambda v, n: None if v is None else round(v, n))
        self.entries.append(ShadowEntry(iso, mode, round(power_w, 1), round(price_imp, 5),
                                        reason=reason, dp_power_w=r(dp_power_w, 1),
                                        price_exp=r(price_exp, 5), value_eur=r(value_eur, 5),
                                        soc_kwh=r(soc_kwh, 3), window=window,
                                        forecast_load_kwh=r(forecast_load_kwh, 4),
                                        forecast_pv_kwh=r(forecast_pv_kwh, 4)))
        del self.entries[:-self.max_entries]

    def add_grid_sample(self, t: datetime, p1_w: float) -> None:
        """Grid power sample (+ import). Each value holds until the next sample (step-wise)."""
        prev = self._grid_prev
        self._grid_prev = (t, p1_w)
        if prev is None or not self.entries:
            return
        t0, w0 = prev
        dt = (t - t0).total_seconds()
        if dt <= 0 or dt > MAX_SAMPLE_GAP_S:
            return
        e = self.entries[-1]
        if t0 < datetime.fromisoformat(e.start):
            return  # sample interval started before this quarter was opened
        e.grid_kwh = (e.grid_kwh or 0.0) + w0 * dt / 3.6e6  # not rounded: thousands of small steps
        e.grid_s += dt

    def close_quarter(self, charge_total: Optional[float], discharge_total: Optional[float],
                      import_total: Optional[float] = None, export_total: Optional[float] = None,
                      soc_end_kwh: Optional[float] = None, eta_c: float = 0.93) -> None:
        """Called at a boundary, before open_quarter: fill the previous quarter's actuals.

        import_total/export_total: grid meter registers (kWh, summed over tariffs). A missing
        value at either boundary leaves the quarter's grid registers unknown (never zero).
        """
        if import_total is None or export_total is None:
            self._grid_counters = None
        else:
            if self._grid_counters is not None and self.entries and self.entries[-1].grid_import_kwh is None:
                i0, x0 = self._grid_counters
                self.entries[-1].grid_import_kwh = round(max(import_total - i0, 0.0), 5)
                self.entries[-1].grid_export_kwh = round(max(export_total - x0, 0.0), 5)
            self._grid_counters = (import_total, export_total)
        if charge_total is None or discharge_total is None:
            self._counters = None
            return
        if self._counters is not None and self.entries and self.entries[-1].actual_charge_kwh is None:
            c0, d0 = self._counters
            e = self.entries[-1]
            e.actual_charge_kwh = round(max(charge_total - c0, 0.0), 4)
            e.actual_discharge_kwh = round(max(discharge_total - d0, 0.0), 4)
            # Inventory: charged energy costs the export price when the house had a surplus (PV).
            p_exp = e.price_exp if e.price_exp is not None else e.price_imp
            surplus = (e.grid_import_kwh is not None and e.grid_export_kwh is not None and
                       e.grid_import_kwh - e.grid_export_kwh + e.actual_discharge_kwh - e.actual_charge_kwh < 0)
            # Earlier quarters with measured counters were counted on the cash basis: the energy
            # already stored when the pool starts was paid there (upgrade to inventory accounting).
            credit = any(x.actual_charge_kwh is not None for x in self.entries[:-1])
            added, cogs = self.inventory.book(e.actual_charge_kwh, p_exp if surplus else e.price_imp,
                                              e.soc_kwh, soc_end_kwh, eta_c, credit_anchor=credit)
            e.charge_cost_eur = None if added is None else round(added, 5)
            e.cogs_eur = None if cogs is None else round(cogs, 5)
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

    def history(self, since: datetime) -> List[dict]:
        """Closed and open quarters since `since`, in the plan's units (ct, W, kWh).

        battery_w: measured average AC power (+ discharge) from the counters, None while open.
        grid_w: measured average grid power (+ import), None if under half the quarter sampled.
        load_w: household net load (load - PV) = grid_w + battery_w; from the meter registers when
            they are known (exact), else from the P1 samples.
        forecast_load_w: the net load the planner assumed for this quarter when it started.
        """
        out = []
        for e in self.entries:
            t = datetime.fromisoformat(e.start)
            if t < since:
                continue
            bw = None if e.actual_net_kwh is None else round(e.actual_net_kwh / 0.25 * 1000)
            gw = (round(e.grid_kwh / e.grid_s * 3.6e6) if e.grid_kwh is not None
                  and e.grid_s >= QUARTER_S / 2 else None)
            ct = (lambda v: None if v is None else round(v * 100, 1))
            window = e.window
            if window is None and e.reason is None:  # logged before windows were recorded
                window = {"DISCHARGE": "discharge", "ABSORB_PV": "absorb"}.get(e.planned_mode)
            out.append({
                "start": e.start, "mode": e.planned_mode, "reason": e.reason, "window": window,
                "power_w": e.dp_power_w if e.dp_power_w is not None else e.planned_power_w,
                "dispatch_w": e.planned_power_w, "price_ct": ct(e.price_imp),
                "export_ct": ct(e.price_exp), "value_ct": ct(e.value_eur), "soc_kwh": e.soc_kwh,
                "battery_w": bw, "grid_w": gw,
                "load_w": _measured_net_w(e, bw, gw),
                "forecast_load_w": _forecast_net_w(e),
            })
        return out

    def forecast_error(self, tz, since: Optional[datetime] = None) -> Optional[dict]:
        """Forecast vs measured net load over the logged quarters (kWh per hour, + = forecast too high).

        Per part of the local day, so a daytime PV error is not hidden by a good night.
        """
        errs: Dict[str, List[float]] = {}
        for e in self.entries:
            if since is not None and datetime.fromisoformat(e.start) < since:
                continue
            f, y = _forecast_net_w(e), _measured_net_w(e, None, None)
            if f is None or y is None:
                continue
            h = datetime.fromisoformat(e.start).astimezone(tz).hour
            band = next(n for n, a, b in FORECAST_BANDS if a <= h < b)
            for k in ("all", band):
                errs.setdefault(k, []).append((f - y) / 1000)
        if not errs:
            return None
        out = {k: {"bias_kwh_h": round(sum(v) / len(v), 3),
                   "mae_kwh_h": round(sum(abs(x) for x in v) / len(v), 3), "quarters": len(v)}
               for k, v in errs.items()}
        out["bands"] = [n for n, _, _ in FORECAST_BANDS]
        return out

    def segments(self, since: datetime) -> List[dict]:
        """Runs of quarters with the same mode and reason: planned vs measured battery energy."""
        segs: List[dict] = []
        for h in self.history(since):
            end = (datetime.fromisoformat(h["start"]) + timedelta(minutes=15)).isoformat()
            planned = (h["power_w"] or 0) / 4000
            actual = None if h["battery_w"] is None else h["battery_w"] / 4000
            last = segs[-1] if segs else None
            if last and last["mode"] == h["mode"] and last["reason"] == h["reason"] and last["end"] == h["start"]:
                last["end"] = end
                last["quarters"] += 1
                last["planned_kwh"] += planned
                last["_prices"].append(h["price_ct"])
                if actual is not None:
                    last["actual_kwh"] = (last["actual_kwh"] or 0.0) + actual
            else:
                segs.append({"start": h["start"], "end": end, "mode": h["mode"], "reason": h["reason"],
                             "quarters": 1, "planned_kwh": planned, "actual_kwh": actual,
                             "_prices": [h["price_ct"]]})
        for g in segs:
            p = [v for v in g.pop("_prices") if v is not None]
            g["min_price_ct"] = min(p) if p else None
            g["max_price_ct"] = max(p) if p else None
            g["planned_kwh"] = round(g["planned_kwh"], 3)
            g["actual_kwh"] = None if g["actual_kwh"] is None else round(g["actual_kwh"], 3)
        return segs

    def to_list(self) -> List[dict]:
        return [asdict(e) for e in self.entries]

    def counters_state(self) -> dict:
        """Counter readings at the start of the open quarter, for storage across restarts."""
        return {"at": self.entries[-1].start if self.entries else None,
                "battery": list(self._counters) if self._counters else None,
                "grid": list(self._grid_counters) if self._grid_counters else None,
                "inventory": self.inventory.to_dict()}
