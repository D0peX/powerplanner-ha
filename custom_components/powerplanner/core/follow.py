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
from typing import Dict, List, Optional, Sequence

from .dispatch import Dispatch
from .models import BatterySpec, Mode


@dataclass
class FollowerConfig:
    bias_w: float = 25.0  # target residual import (discharge) / export (absorb)
    deadband_w: float = 50.0  # ignore setpoint changes smaller than this
    max_step_w: float = 2500.0  # max change per command (ramp limit)
    limit_hysteresis_kwh: float = 0.02  # stop this close to floor/ceiling
    smoothing: float = 1.0  # EMA weight of a new net-load reading (1 = no smoothing)
    min_interval_s: float = 5.0  # evaluate at most this often (the caller throttles)


# Response profiles (user knob "controller response"). Values are starting points, to be tuned
# against the Marstek's measured response latency (unverified, CLAUDE.md section 6).
RESPONSE_PROFILES: Dict[str, FollowerConfig] = {
    # follows every change fast: least import/export, most commands
    "aggressive": FollowerConfig(bias_w=10, deadband_w=20, max_step_w=2500, smoothing=1.0, min_interval_s=2),
    "balanced": FollowerConfig(bias_w=25, deadband_w=50, max_step_w=800, smoothing=0.6, min_interval_s=5),
    # ignores short spikes (kettle, heat-pump start): fewer commands, a bit more grid exchange
    "smooth": FollowerConfig(bias_w=50, deadband_w=100, max_step_w=300, smoothing=0.3, min_interval_s=15),
}


def response_profile(name: str) -> FollowerConfig:
    p = RESPONSE_PROFILES.get(name, RESPONSE_PROFILES["balanced"])
    return FollowerConfig(**vars(p))


def split_setpoint(watts: float, limits: Sequence[float]) -> List[float]:
    """Share one setpoint over several units in proportion to their limit in that direction."""
    total = sum(limits)
    if total <= 0 or watts == 0:
        return [0.0 for _ in limits]
    w = max(min(watts, total), -total)
    return [w * lim / total for lim in limits]


@dataclass
class Setpoint:
    watts: float
    reason: str  # short machine-readable reason: follow_load, follow_surplus, at_floor, ...


class LoadFollower:
    def __init__(self, battery: BatterySpec, config: Optional[FollowerConfig] = None) -> None:
        self.battery = battery
        self.cfg = config or FollowerConfig()
        self.last: float = 0.0
        self._net: Optional[float] = None

    def update(self, d: Dispatch, p1_w: float, battery_w: float, soc_kwh: float) -> Setpoint:
        sp = self._target(d, p1_w, battery_w, soc_kwh)
        if abs(sp.watts - self.last) < self.cfg.deadband_w and not (sp.watts == 0.0 and self.last != 0.0):
            return Setpoint(self.last, sp.reason)
        step = max(min(sp.watts - self.last, self.cfg.max_step_w), -self.cfg.max_step_w)
        self.last = self.last + step
        return Setpoint(self.last, sp.reason)

    def _target(self, d: Dispatch, p1_w: float, battery_w: float, soc_kwh: float) -> Setpoint:
        b, c = self.battery, self.cfg
        raw = p1_w + battery_w  # household load minus PV, without the battery
        self._net = raw if self._net is None else self._net + c.smoothing * (raw - self._net)
        net_w = self._net
        if d.follow and d.mode == Mode.SELF_CONSUME:  # both directions (safe mode)
            if net_w > c.bias_w and soc_kwh > b.e_min + c.limit_hysteresis_kwh:
                return Setpoint(min(net_w - c.bias_w, b.max_discharge_w), "self_consume")
            if net_w < -c.bias_w and soc_kwh < b.e_max - c.limit_hysteresis_kwh:
                return Setpoint(max(net_w + c.bias_w, -b.max_charge_w), "self_consume")
            return Setpoint(0.0, "self_consume")
        if d.follow and d.power_w > 0:
            floor = b.e_min if d.limit_kwh is None else max(d.limit_kwh, b.e_min)
            if soc_kwh <= floor + c.limit_hysteresis_kwh:
                return Setpoint(0.0, "at_floor")
            cap = min(d.power_w, b.max_discharge_w)
            bias = c.bias_w * d.bias_factor  # more margin when exported battery energy is worth little
            return Setpoint(max(min(net_w - bias, cap), 0.0), "follow_load")
        if d.follow and d.power_w < 0:
            ceil = b.e_max if d.limit_kwh is None else min(d.limit_kwh, b.e_max)
            if soc_kwh >= ceil - c.limit_hysteresis_kwh:
                return Setpoint(0.0, "at_ceiling")
            cap = min(-d.power_w, b.max_charge_w)
            surplus = max(min(-net_w - c.bias_w, cap), 0.0)
            topup = min(d.min_charge_w, cap)
            if topup > surplus:  # forecast PV short: the planned charge, the rest from the grid
                return Setpoint(-topup, "absorb_topup")
            return Setpoint(-surplus, "follow_surplus")
        if d.power_w < 0:
            if soc_kwh >= b.e_max - c.limit_hysteresis_kwh:
                return Setpoint(0.0, "at_ceiling")
            return Setpoint(max(d.power_w, -b.max_charge_w), "fixed_charge")
        if d.power_w > 0:
            if soc_kwh <= b.e_min + c.limit_hysteresis_kwh:
                return Setpoint(0.0, "at_floor")
            return Setpoint(min(d.power_w, b.max_discharge_w), "fixed_discharge")
        return Setpoint(0.0, "idle")
