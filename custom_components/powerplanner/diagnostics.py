"""Diagnostics: config, current plan summary and shadow log. Entity ids are redacted
(they can contain an address); coordinates are never included."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import PowerplannerConfigEntry
from .const import ENTITY_KEYS


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: PowerplannerConfigEntry) -> dict[str, Any]:
    coord = entry.runtime_data
    s = coord.data
    plan = None
    if s and s.plan:
        plan = {
            "quarters": len(s.plan.quarters),
            "partial_horizon": s.plan.partial_horizon,
            "terminal_value_ct": s.terminal_value_ct,
            "expected_savings_eur": s.expected_savings_eur,
            "first_quarters": [
                {"start": q.start.isoformat(), "mode": q.mode.value, "power_w": round(q.power_w),
                 "reason": q.reason, "explanation": q.explanation}
                for q in s.plan.quarters[:8]
            ],
        }
    return {
        "config": async_redact_data(dict(entry.data), ENTITY_KEYS),
        "options": async_redact_data(dict(entry.options), ENTITY_KEYS),
        "state": None if s is None else {
            "updated": s.updated.isoformat(), "operating_mode": s.operating_mode, "mode": s.mode,
            "reason": s.reason, "explanation": s.explanation, "soc_kwh": s.soc_kwh,
            "battery": s.battery, "eta_rt": s.eta_rt, "wear_ct": s.wear_ct,
            "stored_cost_ct": s.stored_cost_ct, "stored_value_ct": s.stored_value_ct,
            "load_source": s.load_source, "prices_until": s.prices_until.isoformat() if s.prices_until else None,
            "warnings": s.warnings,
        },
        "plan": plan,
        "shadow": {"summary": coord.shadow.summary(), "last_quarters": coord.shadow.to_list()[-96:]},
    }
