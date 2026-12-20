"""Sensors: current mode/power/reason, economics numbers and the full plan (thin layer)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (SensorDeviceClass, SensorEntity,
                                             SensorEntityDescription, SensorStateClass)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import PowerplannerConfigEntry
from .const import CONF_ENTRY_MODE, DOMAIN, ENTRY_SIZING, SIGNAL_SETPOINT
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from .coordinator import PlannerState, PowerplannerCoordinator
from .sizing_coordinator import SizingCoordinator
from .core.forecast import local_midnight
from .core.summary import quarter_rows, segments

CT_KWH = "ct/kWh"
MAX_STATE_LEN = 255


@dataclass(frozen=True, kw_only=True)
class PPSensorDescription(SensorEntityDescription):
    value_fn: Callable[[PlannerState], Any]
    attrs_fn: Callable[[PlannerState], dict[str, Any]] | None = None


def _current_attrs(s: PlannerState) -> dict[str, Any]:
    c = s.current
    return {
        "operating_mode": s.operating_mode,
        "reason": s.reason,
        "explanation": s.explanation,
        "power_w": s.power_w,
        "margin_ct": s.margin_now_ct,
        "soc_kwh": s.soc_kwh,
        "expected_soc_end_kwh": None if c is None else round(c.soc_end_kwh, 3),
        "plan_mode": s.plan_mode,
        "follow_load": None if s.dispatch is None else s.dispatch.follow,
        "window": None if s.dispatch is None or s.dispatch.window is None else s.dispatch.window.to_dict(),
        "warnings": s.warnings,
    }


def _plan_attrs(s: PlannerState) -> dict[str, Any]:
    if s.plan is None:
        return {"quarters": [], "segments": [], "windows": [], "partial_horizon": None, "warnings": s.warnings}
    return {
        "quarters": quarter_rows(s.plan, s.intervals),
        "segments": [g.to_dict() for g in segments(s.plan, s.intervals)],
        "windows": [w.to_dict() for w in s.windows],
        "partial_horizon": s.plan.partial_horizon,
        "horizon_end": s.horizon_end.isoformat() if s.horizon_end else None,
        "total_cost_eur": round(s.plan.total_cost_eur, 3),
        "baseline_cost_eur": round(s.plan.baseline_cost_eur, 3),
        "load_source": s.load_source,
        "pv_today_remaining_kwh": s.pv_today_kwh,
        "pv_tomorrow_kwh": s.pv_tomorrow_kwh,
        "pv_p90_horizon_kwh": s.pv_p90_horizon_kwh,
        "battery": s.battery,
        "warnings": s.warnings,
    }


SENSORS: tuple[PPSensorDescription, ...] = (
    PPSensorDescription(
        key="mode", translation_key="mode", device_class=SensorDeviceClass.ENUM,
        options=["IDLE", "SELF_CONSUME", "ABSORB_PV", "CHARGE_GRID", "DISCHARGE"],
        value_fn=lambda s: s.mode, attrs_fn=_current_attrs),
    PPSensorDescription(
        key="planned_power", translation_key="planned_power", device_class=SensorDeviceClass.POWER,
        native_unit_of_measurement=UnitOfPower.WATT, state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda s: s.power_w),
    PPSensorDescription(key="reason", translation_key="reason", value_fn=lambda s: s.reason),
    PPSensorDescription(
        key="explanation", translation_key="explanation",
        value_fn=lambda s: (s.explanation or "")[:MAX_STATE_LEN]),
    PPSensorDescription(
        key="margin_now", translation_key="margin_now", entity_category=EntityCategory.DIAGNOSTIC, native_unit_of_measurement=CT_KWH,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
        value_fn=lambda s: s.margin_now_ct),
    PPSensorDescription(
        key="stored_value", translation_key="stored_value", native_unit_of_measurement=CT_KWH,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
        value_fn=lambda s: s.stored_value_ct),
    PPSensorDescription(
        key="stored_cost", translation_key="stored_cost", entity_category=EntityCategory.DIAGNOSTIC, native_unit_of_measurement=CT_KWH,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
        value_fn=lambda s: s.stored_cost_ct,
        attrs_fn=lambda s: {"note": "sunk cost, explanation only; decisions use stored_value"}),
    PPSensorDescription(
        key="terminal_value", translation_key="terminal_value", entity_category=EntityCategory.DIAGNOSTIC, native_unit_of_measurement=CT_KWH,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
        value_fn=lambda s: s.terminal_value_ct),
    PPSensorDescription(
        key="expected_savings", translation_key="expected_savings",
        device_class=SensorDeviceClass.MONETARY, native_unit_of_measurement="EUR",
        suggested_display_precision=2, value_fn=lambda s: s.expected_savings_eur,
        attrs_fn=lambda s: {"horizon_end": s.horizon_end.isoformat() if s.horizon_end else None,
                            "vs": "same horizon without battery, incl. wear"}),
    PPSensorDescription(
        key="efficiency", translation_key="efficiency", entity_category=EntityCategory.DIAGNOSTIC, native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        value_fn=lambda s: None if s.eta_rt is None else round(s.eta_rt * 100, 1),
        attrs_fn=lambda s: {
            "measured_lifetime_uncorrected_pct": None if s.eta_measured_uncorrected is None
            else round(s.eta_measured_uncorrected * 100, 1),
            "wear_ct_per_kwh": s.wear_ct, "min_margin_ct_per_kwh": s.min_margin_ct, **s.eta_info}),
    PPSensorDescription(
        key="standby_loss", translation_key="standby_loss", entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.POWER, native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=1, value_fn=lambda s: s.standby_w,
        attrs_fn=lambda s: dict(s.standby_info)),
    PPSensorDescription(
        key="horizon_end", translation_key="horizon_end", entity_category=EntityCategory.DIAGNOSTIC, device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=lambda s: s.horizon_end,
        attrs_fn=lambda s: {"prices_until": s.prices_until.isoformat() if s.prices_until else None,
                            "partial_horizon": None if s.plan is None else s.plan.partial_horizon}),
    PPSensorDescription(
        key="pv_forecast_horizon", translation_key="pv_forecast_horizon", entity_category=EntityCategory.DIAGNOSTIC,
        device_class=SensorDeviceClass.ENERGY, native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=lambda s: s.pv_p50_horizon_kwh,
        attrs_fn=lambda s: {"p90_kwh": s.pv_p90_horizon_kwh, "today_remaining_kwh": s.pv_today_kwh,
                            "tomorrow_kwh": s.pv_tomorrow_kwh,
                            "note": "rule of thumb: forecast totals spread by sun elevation"}),
    PPSensorDescription(
        key="shadow_agreement", translation_key="shadow_agreement", entity_category=EntityCategory.DIAGNOSTIC, native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
        value_fn=lambda s: None if s.shadow_summary.get("direction_agreement") is None
        else round(s.shadow_summary["direction_agreement"] * 100),
        attrs_fn=lambda s: dict(s.shadow_summary)),
)


class PlanSensor(CoordinatorEntity[PowerplannerCoordinator], SensorEntity):
    """Full quarter array; excluded from the recorder (attribute size limit)."""

    _attr_has_entity_name = True
    _attr_translation_key = "plan"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _unrecorded_attributes = frozenset({"quarters", "segments", "windows", "battery", "warnings"})

    def __init__(self, coordinator: PowerplannerCoordinator, device: DeviceInfo) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_plan"
        self.entity_id = f"sensor.{DOMAIN}_plan"
        self._attr_device_info = device

    @property
    def native_value(self) -> int:
        s = self.coordinator.data
        return 0 if s.plan is None else len(s.plan.quarters)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return _plan_attrs(self.coordinator.data)


class HistorySensor(CoordinatorEntity[PowerplannerCoordinator], SensorEntity):
    """What happened per quarter since yesterday 00:00 local; excluded from the recorder."""

    _attr_has_entity_name = True
    _attr_translation_key = "history"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _unrecorded_attributes = frozenset({"quarters", "segments"})

    def __init__(self, coordinator: PowerplannerCoordinator, device: DeviceInfo) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_history"
        self.entity_id = f"sensor.{DOMAIN}_history"
        self._attr_device_info = device

    def _since(self):
        c = self.coordinator
        return local_midnight(c.data.updated if c.data else dt_util.utcnow(), c.tz, -1)

    @property
    def native_value(self) -> int:
        return len(self.coordinator.shadow.history(self._since()))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        since = self._since()
        sh = self.coordinator.shadow
        return {"since": since.isoformat(), "quarters": sh.history(since), "segments": sh.segments(since),
                # Whole log (7 days): forecast vs measured net load per part of the day.
                "forecast_error": sh.forecast_error(self.coordinator.tz)}


class SavingsSensor(CoordinatorEntity[PowerplannerCoordinator], SensorEntity):
    """Realised saving vs the same household without a battery, incl. wear (core/savings.py).

    today: the running local day, resets at midnight. total: sum over all recorded days; HA's
    long-term statistics turn it into savings per day/month/year. The state is not SOC-adjusted
    (over many days the SOC changes cancel); the per-day attributes show the adjusted value and
    the hindsight comparison.
    """

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = "EUR"
    _attr_suggested_display_precision = 2
    _unrecorded_attributes = frozenset({"days"})

    def __init__(self, coordinator: PowerplannerCoordinator, device: DeviceInfo, kind: str) -> None:
        super().__init__(coordinator)
        self.kind = kind
        self._attr_translation_key = f"savings_{kind}"
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_savings_{kind}"
        self.entity_id = f"sensor.{DOMAIN}_savings_{kind}"
        self._attr_device_info = device

    def _today(self) -> dict[str, Any] | None:
        c = self.coordinator
        date = local_midnight(c.data.updated if c.data else dt_util.utcnow(), c.tz).date().isoformat()
        return next((d for d in c.days if d["date"] == date), None)

    @property
    def last_reset(self):
        if self.kind != "today":
            return None
        c = self.coordinator
        return local_midnight(c.data.updated if c.data else dt_util.utcnow(), c.tz)

    @property
    def native_value(self) -> float | None:
        if self.kind == "today":
            d = self._today()
            return None if d is None else round(d["saving_eur"], 3)
        return round(sum(d["saving_eur"] for d in self.coordinator.days), 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        days = self.coordinator.days
        if self.kind == "today":
            return dict(self._today() or {})
        return {"since": days[0]["date"] if days else None, "days_recorded": len(days),
                "days": list(reversed(days[-31:]))}


class PPSensor(CoordinatorEntity[PowerplannerCoordinator], SensorEntity):
    _attr_has_entity_name = True
    entity_description: PPSensorDescription

    def __init__(self, coordinator: PowerplannerCoordinator, description: PPSensorDescription,
                 device: DeviceInfo) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{description.key}"
        self.entity_id = f"sensor.{DOMAIN}_{description.key}"  # stable prefix, no area name
        self._attr_device_info = device

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        fn = self.entity_description.attrs_fn
        return fn(self.coordinator.data) if fn else None


def device_info(entry: ConfigEntry) -> DeviceInfo:
    name = ("Powerplanner battery sizing" if entry.data.get(CONF_ENTRY_MODE) == ENTRY_SIZING
            else "Powerplanner")
    return DeviceInfo(identifiers={(DOMAIN, entry.entry_id)}, name=name,
                      manufacturer="powerplanner-ha", entry_type=DeviceEntryType.SERVICE,
                      sw_version="0.5.0")


async def async_setup_entry(hass: HomeAssistant, entry: PowerplannerConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    device = device_info(entry)
    if entry.data.get(CONF_ENTRY_MODE) == ENTRY_SIZING:
        async_add_entities([SizingSensor(entry.runtime_data, device)])
        return
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [PPSensor(coordinator, d, device) for d in SENSORS]
    entities.append(PlanSensor(coordinator, device))
    entities.append(HistorySensor(coordinator, device))
    entities.append(SavingsSensor(coordinator, device, "today"))
    entities.append(SavingsSensor(coordinator, device, "total"))
    entities.append(SetpointSensor(coordinator, device))
    entities.append(ControlSensor(coordinator, device))
    async_add_entities(entities)


class SetpointSensor(CoordinatorEntity[PowerplannerCoordinator], SensorEntity):
    """Shadow load follower: the setpoint the battery would get now (never sent in shadow mode)."""

    _attr_has_entity_name = True
    _attr_translation_key = "setpoint"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: PowerplannerCoordinator, device: DeviceInfo) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_setpoint"
        self.entity_id = f"sensor.{DOMAIN}_setpoint"
        self._attr_device_info = device

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(
            self.hass, f"{SIGNAL_SETPOINT}_{self.coordinator.config_entry.entry_id}", self.async_write_ha_state))

    @property
    def native_value(self) -> float | None:
        return self.coordinator.setpoint.get("watts")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {k: v for k, v in self.coordinator.setpoint.items() if k != "watts"} | {
            "operating_mode": self.coordinator.data.operating_mode if self.coordinator.data else None}


class ControlSensor(CoordinatorEntity[PowerplannerCoordinator], SensorEntity):
    """Who drives the battery: shadow, active, refused (with reason), mismatch (read-back) or no_data
    (meter, battery power or SOC unavailable: battery idles, reason says since when)."""

    _attr_has_entity_name = True
    _attr_translation_key = "control"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["shadow", "active", "refused", "mismatch", "no_data"]

    def __init__(self, coordinator: PowerplannerCoordinator, device: DeviceInfo) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_control"
        self.entity_id = f"sensor.{DOMAIN}_control"
        self._attr_device_info = device

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(
            self.hass, f"{SIGNAL_SETPOINT}_{self.coordinator.config_entry.entry_id}", self.async_write_ha_state))

    @property
    def native_value(self) -> str:
        if self.coordinator.cfg.get("operating_mode") != "active":
            return "shadow"
        return self.coordinator.control.get("state", "shadow")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {k: v for k, v in self.coordinator.control.items() if k != "state"}


class SizingSensor(CoordinatorEntity[SizingCoordinator], SensorEntity):
    """Sizing mode: recommended number of units under the 2027 rules (0 = none pays off).

    Attributes hold the full comparison per rule set (core/sizing.py), the history covered and
    the assumptions, plus the run status and progress while a computation runs.
    """

    _attr_has_entity_name = True
    _attr_translation_key = "sizing"
    _attr_icon = "mdi:battery-plus-variant"
    _unrecorded_attributes = frozenset({"scenarios", "battery", "coverage"})

    def __init__(self, coordinator: SizingCoordinator, device: DeviceInfo) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_sizing"
        self.entity_id = f"sensor.{DOMAIN}_sizing"
        self._attr_device_info = device

    @property
    def native_value(self) -> int | None:
        return (self.coordinator.data or {}).get("recommended_units", {}).get("2027")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        c, d = self.coordinator, self.coordinator.data or {}
        return {"status": c.status, "progress": c.progress or None, "error": c.error or d.get("error"),
                "computed_at": d.get("computed_at"), "source": d.get("source"),
                "recommended_units": d.get("recommended_units"), "coverage": d.get("coverage"),
                "hours_without_price": d.get("hours_without_price"),
                "wear_ct_per_kwh": d.get("wear_ct_per_kwh"), "battery": d.get("battery"),
                "scenarios": d.get("scenarios")}
