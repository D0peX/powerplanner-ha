"""Connector presets: detect known integrations from entity ids and fill the config.

Pure Python (no homeassistant import) so detection is unit-testable. Input is the set of
entity ids in the state machine. Every preset only proposes entity ids; the user can still
choose "manual" for any signal.

Known presets (entity naming verified on a reference install, Nov 2026):
  - Marstek Venus via the fonske Modbus TCP YAML package: `marstek_<unit>_*`, unit m1..m4.
  - DSMR smart meter (HA `dsmr` integration, English entity names): `<prefix>_power_consumption`,
    `_power_production`, `_energy_consumption_tarif_1/2`, `_energy_production_tarif_1/2`.
  - Forecast.Solar: `energy_production_today_remaining`, `energy_production_tomorrow`,
    `power_highest_peak_time_today/_tomorrow` (same prefix/suffix per plane).
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional

MARSTEK_SOC = re.compile(r"^sensor\.marstek_(m\d+)_battery_state_of_charge$")
DSMR_POWER = re.compile(r"^sensor\.(.+)_power_consumption$")
FS_REMAINING = re.compile(r"^sensor\.(.*)energy_production_today_remaining(.*)$")


def marstek_units(entity_ids: Iterable[str]) -> List[str]:
    """Units (m1, m2, ...) whose core entities all exist, sorted."""
    ids = set(entity_ids)
    out = []
    for e in ids:
        m = MARSTEK_SOC.match(e)
        if m and all(x in ids for x in battery_entities(marstek_battery(m.group(1)))):
            out.append(m.group(1))
    return sorted(out, key=lambda u: int(u[1:]))


BATTERY_ENTITY_KEYS = ("soc", "power", "capacity_entity", "max_charge_entity", "max_discharge_entity",
                       "charge_counter", "discharge_counter")


def battery_entities(battery: Dict[str, object]) -> List[str]:
    return [str(battery[k]) for k in BATTERY_ENTITY_KEYS if battery.get(k)]


def marstek_battery(unit: str) -> Dict[str, object]:
    """Battery config for one Marstek unit (fonske package). AC power: + = discharge.

    Power limits are read from the register read-back sensors (`*_number`): the package's
    number/select entities are `optimistic` and show what was written, not what the device has.
    `control` holds the write entities and their read-back sensors (used only in active mode).
    """
    p = f"marstek_{unit}"
    return {
        "name": f"Marstek {unit}",
        "soc": f"sensor.{p}_battery_state_of_charge",
        "power": f"sensor.{p}_ac_power",
        "invert": False,
        "capacity_entity": f"sensor.{p}_battery_total_energy",
        "max_charge_entity": f"sensor.{p}_max_charge_power_number",
        "max_discharge_entity": f"sensor.{p}_max_discharge_power_number",
        "charge_counter": f"sensor.{p}_lifetime_charging_energy",
        "discharge_counter": f"sensor.{p}_lifetime_discharging_energy",
        "control": marstek_control(unit),
    }


def marstek_control(unit: str) -> Dict[str, str]:
    """Write entities of the fonske package plus the register sensors that read them back."""
    p = f"marstek_{unit}"
    return {
        "type": "marstek_fonske",
        "rs485": f"select.{p}_rs485_control_mode",            # disable | enable
        "forcible": f"select.{p}_forcible_charge_discharge",   # stop | charge | discharge
        "charge_power": f"number.{p}_forcible_charge_power",   # W
        "discharge_power": f"number.{p}_forcible_discharge_power",
        "rb_rs485": f"sensor.{p}_rs485_control_mode_number",   # 21930 enable / 21947 disable
        "rb_forcible": f"sensor.{p}_forcible_charge_discharge_number",  # 0 / 1 / 2
        "rb_charge_power": f"sensor.{p}_forcible_charge_power_number",
        "rb_discharge_power": f"sensor.{p}_forcible_discharge_power_number",
    }


def control_entities(battery: Dict[str, object]) -> List[str]:
    c = battery.get("control") or {}
    return [v for k, v in c.items() if k != "type"] if isinstance(c, dict) else []


def dsmr_meter(entity_ids: Iterable[str]) -> Optional[Dict[str, object]]:
    ids = set(entity_ids)
    for e in sorted(ids):
        m = DSMR_POWER.match(e)
        if not m:
            continue
        p = f"sensor.{m.group(1)}"
        imp = [f"{p}_energy_consumption_tarif_{i}" for i in (1, 2)]
        exp = [f"{p}_energy_production_tarif_{i}" for i in (1, 2)]
        if all(x in ids for x in imp + exp + [f"{p}_power_production"]):
            return {"import_power": e, "export_power": f"{p}_power_production",
                    "import_counters": imp, "export_counters": exp}
    return None


def forecast_solar(entity_ids: Iterable[str]) -> Optional[Dict[str, str]]:
    ids = set(entity_ids)
    for e in sorted(ids):
        m = FS_REMAINING.match(e)
        if not m:
            continue
        pre, suf = m.group(1), m.group(2)
        out = {"today_remaining": e,
               "tomorrow": f"sensor.{pre}energy_production_tomorrow{suf}",
               "peak_today": f"sensor.{pre}power_highest_peak_time_today{suf}",
               "peak_tomorrow": f"sensor.{pre}power_highest_peak_time_tomorrow{suf}"}
        if out["tomorrow"] in ids:
            return {k: v for k, v in out.items() if v in ids}
    return None
