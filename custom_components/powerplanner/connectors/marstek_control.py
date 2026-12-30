"""Active control of Marstek Venus units through the fonske Modbus YAML package.

HA layer (uses services and states). Only used when the user sets the operating mode to
`active`. Writes go through the package's template entities (`select.*`, `number.*`), which
call `modbus.write_register`. Those entities are `optimistic`, so every command is verified
against the register read-back sensors (`sensor.*_number`, scan interval 10-30 s).

Command sequence for a setpoint W (+ discharge, - charge), per unit:
  1. RS485 control enabled (register 42000 = 0x55AA); otherwise registers 42010-42021 are ignored.
  2. forcible power (42020 charge / 42021 discharge) = |W|
  3. forcible mode (42010) = stop / charge / discharge
Stop = forcible mode `stop`, power 0, RS485 control stays enabled, so the battery idles and
does not fall back to its own work mode. RS485 control is checked in every mode, stop included:
if something else disables it while the battery idles, the read-back shows a mismatch and it is
re-enabled (30 Dec 2026: writing the work mode, register 43000, makes the firmware disable RS485
control; enabling RS485 control sets the work mode to anti-feed).
Release (back to shadow by the user's choice is NOT release): RS485 control disabled, the
device runs its own work mode again. Only on explicit request.

Unverified (CLAUDE.md section 6): whether a forcible command expires (watchdog), minimum write
interval, response latency. The verify loop re-sends on mismatch, so a silent expiry or a lost
write is corrected within VERIFY_AFTER_S.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..core.follow import split_setpoint

_LOGGER = logging.getLogger(__name__)

RS485_ENABLE, RS485_DISABLE = 21930, 21947
FORCIBLE_CODE = {"stop": 0, "charge": 1, "discharge": 2}
POWER_WRITE_MIN_S = 5  # power changes in the same direction at most this often
VERIFY_AFTER_S = 45  # read-back latency up to 30 s (scan interval) + margin
POWER_TOLERANCE_W = 20


def _num(hass: HomeAssistant, entity_id: str | None) -> float | None:
    st = hass.states.get(entity_id) if entity_id else None
    if st is None:
        return None
    try:
        return float(st.state)
    except ValueError:
        return None


@dataclass
class UnitState:
    mode: str | None = None  # last written forcible option
    power: int | None = None  # last written power (W, absolute)
    written_at: datetime | None = None
    power_at: datetime | None = None
    rs485_at: datetime | None = None  # last RS485-enable write (read-back lags up to 30 s)
    mismatches: int = 0


@dataclass
class MarstekUnit:
    name: str
    control: dict[str, str]
    state: UnitState = field(default_factory=UnitState)

    def entities(self) -> list[str]:
        return [v for k, v in self.control.items() if k != "type"]


class MarstekController:
    """One or more Marstek units driven as one virtual battery."""

    def __init__(self, hass: HomeAssistant, batteries: list[dict[str, Any]]) -> None:
        self.hass = hass
        self.units = [MarstekUnit(str(b.get("name")), dict(b["control"]))
                      for b in batteries if isinstance(b.get("control"), dict)]
        self.limits_c = [float(b.get("_max_charge_w") or 0) for b in batteries]
        self.limits_d = [float(b.get("_max_discharge_w") or 0) for b in batteries]
        self.writes = 0
        self.last_error: str | None = None
        self.target_w: float | None = None

    # ------------------------------------------------------------------ checks
    def missing_entities(self) -> list[str]:
        return [e for u in self.units for e in u.entities() if self.hass.states.get(e) is None]

    def set_limits(self, charge: list[float], discharge: list[float]) -> None:
        self.limits_c, self.limits_d = list(charge), list(discharge)

    # ------------------------------------------------------------------ writes
    async def _select(self, entity_id: str, option: str) -> None:
        await self.hass.services.async_call("select", "select_option",
                                            {"entity_id": entity_id, "option": option}, blocking=True)
        self.writes += 1

    async def _number(self, entity_id: str, value: float) -> None:
        await self.hass.services.async_call("number", "set_value",
                                            {"entity_id": entity_id, "value": int(round(value))}, blocking=True)
        self.writes += 1

    async def apply(self, watts: float, force: bool = False) -> None:
        """Bring every unit to its share of `watts` (+ discharge, - charge)."""
        self.target_w = watts
        lim = self.limits_d if watts > 0 else self.limits_c
        if len(lim) != len(self.units) or sum(lim) <= 0:
            lim = [1.0] * len(self.units)
        shares = split_setpoint(watts, lim) if watts else [0.0] * len(self.units)
        now = dt_util.utcnow()
        try:
            for u, w in zip(self.units, shares):
                await self._apply_unit(u, w, now, force)
            self.last_error = None
        except Exception as err:  # noqa: BLE001 - never let a write error kill the coordinator
            self.last_error = f"{type(err).__name__}: {err}"
            _LOGGER.warning("Marstek write failed: %s", self.last_error)

    async def _apply_unit(self, u: MarstekUnit, w: float, now: datetime, force: bool) -> None:
        c, s = u.control, u.state
        mode = "discharge" if w > 0.5 else ("charge" if w < -0.5 else "stop")
        power = int(round(abs(w))) if mode != "stop" else 0
        if _num(self.hass, c["rb_rs485"]) != RS485_ENABLE and (
                force or s.rs485_at is None or (now - s.rs485_at).total_seconds() >= VERIFY_AFTER_S):
            # Re-send only after the read-back had time to catch up, not on every follower step.
            await self._select(c["rs485"], "enable")
            s.rs485_at = now
        direction_change = mode != s.mode
        if mode != "stop" and (force or direction_change or s.power is None or (
                abs(power - s.power) >= 1 and (s.power_at is None or
                                               (now - s.power_at).total_seconds() >= POWER_WRITE_MIN_S))):
            await self._number(c["charge_power" if mode == "charge" else "discharge_power"], power)
            s.power, s.power_at = power, now
        if force or direction_change:
            await self._select(c["forcible"], mode)
            s.mode, s.written_at = mode, now
            if mode == "stop":
                s.power = 0

    async def stop(self) -> None:
        """Battery idles: forcible stop, RS485 control left enabled."""
        await self.apply(0.0, force=True)

    async def release(self) -> None:
        """Hand the battery back to its own work mode (RS485 control disabled)."""
        await self.stop()
        for u in self.units:
            await self._select(u.control["rs485"], "disable")
            u.state = UnitState()

    # ------------------------------------------------------------------ read-back
    def verify(self) -> list[str]:
        """Units whose read-back disagrees with the last command (after the latency window)."""
        now = dt_util.utcnow()
        bad = []
        for u in self.units:
            c, s = u.control, u.state
            if s.mode is None or s.written_at is None or (now - s.written_at).total_seconds() < VERIFY_AFTER_S:
                continue
            if s.power_at and (now - s.power_at).total_seconds() < VERIFY_AFTER_S:
                continue
            rs485_lag = s.rs485_at is not None and (now - s.rs485_at).total_seconds() < VERIFY_AFTER_S
            if _num(self.hass, c["rb_rs485"]) != RS485_ENABLE and not rs485_lag:
                s.mismatches += 1
                bad.append(f"{u.name} (RS485 control off)")
                continue
            ok = _num(self.hass, c["rb_forcible"]) == FORCIBLE_CODE[s.mode]
            if ok and s.mode != "stop":
                rb_p = _num(self.hass, c["rb_charge_power" if s.mode == "charge" else "rb_discharge_power"])
                ok = rb_p is not None and abs(rb_p - (s.power or 0)) <= POWER_TOLERANCE_W
            if not ok:
                s.mismatches += 1
                bad.append(u.name)
        return bad

    def status(self) -> dict[str, Any]:
        return {
            "target_w": None if self.target_w is None else round(self.target_w),
            "writes": self.writes,
            "last_error": self.last_error,
            "units": [{"name": u.name, "mode": u.state.mode, "power_w": u.state.power,
                       "readback_mode": _num(self.hass, u.control["rb_forcible"]),
                       "readback_rs485": _num(self.hass, u.control["rb_rs485"]),
                       "mismatches": u.state.mismatches} for u in self.units],
        }
