"""Load follower: turns a quarter's Dispatch into a battery setpoint from live P1 readings.

Pure Python, never import homeassistant. Runs on every P1 update (DSMR5: ~1 s), but the
caller rate-limits commands (Modbus write path, read-back latency up to 30 s).

Sign conventions: p1_w + = import; battery_w and setpoint + = discharge, - = charge (AC).
Household net load (load - PV) = p1_w + battery_w (CLAUDE.md section 4).

Follow discharge: cover the net load, never export battery energy; aim for a small import
(`bias_w`) so meter noise does not push energy out. Stop at the window floor.
Follow absorb: charge from PV surplus only, never from the grid; aim for a small export
(`bias_w`) for the same reason. Stop at the window ceiling.
Fixed (grid charge): the planned power, clamped by SOC limits.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .dispatch import Dispatch
from .models import BatterySpec


@dataclass
class FollowerConfig:
    bias_w: float = 25.0  # target residual import (discharge) / export (absorb)
    deadband_w: float = 50.0  # ignore setpoint changes smaller than this
    max_step_w: float = 2500.0  # max change per command (ramp limit)
    limit_hysteresis_kwh: float = 0.02  # stop this close to floor/ceiling


@dataclass
class Setpoint:
    watts: float
    reason: str  # short machine-readable reason: follow_load, follow_surplus, at_floor, ...


class LoadFollower:
    def __init__(self, battery: BatterySpec, config: Optional[FollowerConfig] = None) -> None:
        self.battery = battery
        self.cfg = config or FollowerConfig()
        self.last: float = 0.0

    def update(self, d: Dispatch, p1_w: float, battery_w: float, soc_kwh: float) -> Setpoint:
        sp = self._target(d, p1_w, battery_w, soc_kwh)
        if abs(sp.watts - self.last) < self.cfg.deadband_w and not (sp.watts == 0.0 and self.last != 0.0):
            return Setpoint(self.last, sp.reason)
        step = max(min(sp.watts - self.last, self.cfg.max_step_w), -self.cfg.max_step_w)
        self.last = self.last + step
        return Setpoint(self.last, sp.reason)

    def _target(self, d: Dispatch, p1_w: float, battery_w: float, soc_kwh: float) -> Setpoint:
        b, c = self.battery, self.cfg
        net_w = p1_w + battery_w  # household load minus PV, without the battery
        if d.follow and d.power_w > 0:
            floor = b.e_min if d.limit_kwh is None else max(d.limit_kwh, b.e_min)
            if soc_kwh <= floor + c.limit_hysteresis_kwh:
                return Setpoint(0.0, "at_floor")
            cap = min(d.power_w, b.max_discharge_w)
            return Setpoint(max(min(net_w - c.bias_w, cap), 0.0), "follow_load")
        if d.follow and d.power_w < 0:
            ceil = b.e_max if d.limit_kwh is None else min(d.limit_kwh, b.e_max)
            if soc_kwh >= ceil - c.limit_hysteresis_kwh:
                return Setpoint(0.0, "at_ceiling")
            cap = min(-d.power_w, b.max_charge_w)
            return Setpoint(-max(min(-net_w - c.bias_w, cap), 0.0), "follow_surplus")
        if d.power_w < 0:
            if soc_kwh >= b.e_max - c.limit_hysteresis_kwh:
                return Setpoint(0.0, "at_ceiling")
            return Setpoint(max(d.power_w, -b.max_charge_w), "fixed_charge")
        if d.power_w > 0:
            if soc_kwh <= b.e_min + c.limit_hysteresis_kwh:
                return Setpoint(0.0, "at_floor")
            return Setpoint(min(d.power_w, b.max_discharge_w), "fixed_discharge")
        return Setpoint(0.0, "idle")
