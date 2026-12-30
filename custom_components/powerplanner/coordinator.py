"""Coordinator: gathers inputs from HA entities, runs the pure planner, keeps shadow state.

Runs at every quarter boundary (+5 s). Never writes to a device (shadow mode, v0.1).
Data problems never raise: the result carries `DATA_STALE_SAFE_MODE` and a readable reason, so
the entities stay available and explain themselves (CLAUDE.md sections 1.7 and 7).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components import persistent_notification
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.history import state_changes_during_period
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (async_call_later, async_track_state_change_event,
                                         async_track_time_change)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONF_BATTERIES, CONF_DOD, CONF_ENERGY_TAX_CT, CONF_ENERGY_TAX_2027_CT, CONF_ETA_RT, CONF_EXPORT_COUNTERS,
    CONF_EXPORT_FEE_CT, CONF_EXPORT_POWER, CONF_EXPORT_VAT, CONF_FALLBACK_LOAD_W,
    CONF_IMPORT_COUNTERS, CONF_MAX_CHARGE_W, CONF_MAX_DISCHARGE_W, CONF_MAX_SOC,
    CONF_MIN_MARGIN_CT, CONF_MIN_SOC, CONF_PRICE_ATTR_TODAY, CONF_PRICE_ATTR_TOMORROW,
    CONF_PRICE_ENTITY, CONF_PRICE_SOURCE, CONF_PRICES_ARE, CONF_PURCHASE_FEE_CT,
    CONF_PURCHASE_PRICE, CONF_PV_P90_FRACTION, CONF_SAFE_MODE, CONF_SOLAR_PEAK_TODAY,
    CONF_SOLAR_PEAK_TOMORROW, CONF_SOLAR_TODAY_REMAINING, CONF_SOLAR_TOMORROW, CONF_TARIFF_MODE,
    CONF_TIBBER_HOME, CONF_VAT_PCT, CONF_WARRANTY_CYCLES, CONF_WEAR_CT, DEFAULTS, DOMAIN,
    PRICE_REFRESH_MINUTES, PRICE_RETRY_MINUTES, PRICE_SOURCE_ATTRIBUTES, PRICE_SOURCE_TIBBER,
    LOAD_PROFILE_DAYS, PROFILE_DAYS, PROFILE_REFRESH_HOURS, PUBLISH_HOUR, STORAGE_VERSION, VALUE_MAX_AGE_MINUTES,
    CONF_WINDOW_TOL_CT, FOLLOW_MIN_INTERVAL_S, SIGNAL_SETPOINT, CONF_IMPORT_POWER,
    CONF_OPERATING_MODE, CONF_RESPONSE, FOREIGN_WRITER_PREFIXES, CONF_ETA_SOURCE, EFFICIENCY_DAYS,
    MISSING_NOTIFY_S,
)
from .core import reasons
from .core.dispatch import Dispatch, Window, dispatch_for, windows
from .core.economics import StoredCostTracker, wear_from_purchase
from .core.follow import LoadFollower, response_profile
from .connectors.marstek_control import MarstekController
from .core.models import Mode
from .core.forecast import (LIVE_PROFILE, LoadProfile, PVHistory, build_intervals, build_load_profile,
                            estimated_load_hourly, export_prices, local_midnight, net_load_hourly)
from .core.models import QUARTER, BatterySpec, Interval, Plan, PlannerConfig, QuarterPlan
from .core.planner import plan as run_plan
from .core.prices import parse_price_list, parse_tibber_get_prices, to_quarters
from .core.savings import day_summary, merge_days
from .core.shadow import ShadowLog
from .core.solar import p90_from_p50, solar_noon, spread_total
from .core.standby import StandbyEstimate, estimate_standby_w
from .core.efficiency import full_charge_window, EfficiencyEstimate, measure_eta_rt
from .core.tariff import nl_profile

_LOGGER = logging.getLogger(__name__)

POWER_UNITS = {"W": 1.0, "kW": 1000.0, "MW": 1e6}
ENERGY_UNITS = {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0}


@dataclass
class PlannerState:
    """Everything the entities publish. `plan` is None in safe mode."""

    updated: datetime
    operating_mode: str = "shadow"
    plan: Plan | None = None
    intervals: list[Interval] = field(default_factory=list)
    windows: list[Window] = field(default_factory=list)
    dispatch: Dispatch | None = None
    plan_mode: str | None = None  # the DP's label for this quarter (before windows)
    current: QuarterPlan | None = None
    mode: str = "IDLE"
    power_w: float = 0.0
    reason: str = reasons.DATA_STALE_SAFE_MODE
    explanation: str = ""
    horizon_end: datetime | None = None
    prices_until: datetime | None = None
    soc_kwh: float | None = None
    battery: dict[str, Any] = field(default_factory=dict)
    eta_rt: float | None = None
    eta_measured_uncorrected: float | None = None
    standby_w: float | None = None
    eta_info: dict[str, Any] = field(default_factory=dict)
    standby_info: dict[str, Any] = field(default_factory=dict)
    wear_ct: float | None = None
    min_margin_ct: float | None = None
    stored_cost_ct: float | None = None
    stored_value_ct: float | None = None
    terminal_value_ct: float | None = None
    margin_now_ct: float | None = None
    expected_savings_eur: float | None = None
    load_source: str = ""
    pv_today_kwh: float | None = None
    pv_tomorrow_kwh: float | None = None
    pv_p50_horizon_kwh: float | None = None
    pv_p90_horizon_kwh: float | None = None
    warnings: list[str] = field(default_factory=list)
    shadow_summary: dict[str, Any] = field(default_factory=dict)


class PowerplannerCoordinator(DataUpdateCoordinator[PlannerState]):
    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=DOMAIN, update_interval=None)
        self.cfg: dict[str, Any] = {**DEFAULTS, **entry.data, **entry.options}
        self.tz = ZoneInfo(hass.config.time_zone)
        c = self.cfg
        self.tariff = nl_profile(
            energy_tax=float(c[CONF_ENERGY_TAX_CT]) / 100, purchase_fee=float(c[CONF_PURCHASE_FEE_CT]) / 100,
            vat=float(c[CONF_VAT_PCT]) / 100, export_vat=bool(c[CONF_EXPORT_VAT]),
            export_fee=float(c[CONF_EXPORT_FEE_CT]) / 100,
            netting_until_2027=c[CONF_TARIFF_MODE] != "nl_no_netting", tz=hass.config.time_zone,
            energy_tax_2027=float(c[CONF_ENERGY_TAX_2027_CT]) / 100)
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._prices: list[tuple[datetime, float]] = []
        self._prices_fetched: datetime | None = None
        self._price_error: str | None = None
        self._profile: LoadProfile | None = None
        self._profile_at: datetime | None = None
        self._last_valid: dict[str, tuple[float, datetime]] = {}
        self.shadow = ShadowLog()
        self.pv_history = PVHistory()
        # Live inputs the follower needs; while any is missing the battery idles (never guess).
        self.missing: list[str] = []
        self.missing_since: datetime | None = None
        self._missing_timer: Any = None
        self._missing_notified = False
        self.days: list[dict[str, Any]] = []  # realised money per local day (core/savings.py)
        self._days_seeded = False
        self.tracker: StoredCostTracker | None = None
        self._tracker_counters: tuple[float, float] | None = None
        self._tracker_estimated = True
        self.follower: LoadFollower | None = None
        self.spec: BatterySpec | None = None
        self.setpoint: dict[str, Any] = {"watts": None, "reason": "no plan"}
        self._follow_at: datetime | None = None
        self.controller: MarstekController | None = None
        self.control: dict[str, Any] = {"state": "shadow"}
        self._control_busy = False
        self._unit_limits: tuple[list[float], list[float]] = ([], [])
        self._standby: StandbyEstimate | None = None
        self._standby_units: list[dict[str, Any]] = []
        self._standby_at: datetime | None = None
        self._eta: EfficiencyEstimate | None = None
        self._eta_note = "not measured yet"

    # ---------------------------------------------------------------- lifecycle
    async def async_load(self) -> None:
        data = await self._store.async_load() or {}
        self.shadow = ShadowLog(entries=data.get("shadow", []), counters=data.get("shadow_counters"))
        self.days = list(data.get("days", []))
        self.pv_history = PVHistory(data.get("pv_history"))
        if not self.pv_history.q:  # first start of v0.5.5: seed from the quarter log (7 days)
            for e in self.shadow.entries:
                if e.forecast_pv_kwh is not None:
                    self.pv_history.record(datetime.fromisoformat(e.start), e.forecast_pv_kwh)
        t = data.get("tracker")
        if t:
            self.tracker = StoredCostTracker(t["eta_c"], t["eta_d"], t["energy_dc_kwh"], t["cost_eur"])
            self._tracker_estimated = t.get("estimated", True)

    @callback
    def start_schedule(self) -> None:
        unsub = async_track_time_change(self.hass, self._on_tick, minute=[0, 15, 30, 45], second=5)
        self.config_entry.async_on_unload(unsub)
        self.config_entry.async_on_unload(self._cancel_missing_timer)
        watch = [e for e in (self.cfg.get(CONF_IMPORT_POWER), self.cfg.get(CONF_EXPORT_POWER)) if e]
        watch += [b["power"] for b in self._batteries() if b.get("power")]
        self.config_entry.async_on_unload(self.async_add_listener(self.update_setpoint))
        if self.cfg.get(CONF_IMPORT_POWER):
            self.config_entry.async_on_unload(
                async_track_state_change_event(self.hass, watch, self._on_meter))

    @callback
    def _on_meter(self, _event: Any) -> None:
        now = dt_util.utcnow()
        min_s = response_profile(self.cfg.get(CONF_RESPONSE, "balanced")).min_interval_s or FOLLOW_MIN_INTERVAL_S
        if self._follow_at and (now - self._follow_at).total_seconds() < min_s:
            return
        self._follow_at = now
        self.update_setpoint()

    @callback
    def update_setpoint(self) -> None:
        """Load follower: the setpoint for now. Written to the battery only in active mode."""
        s = self.data
        d = None if s is None else s.dispatch
        if s is not None and d is None and self.spec is not None:  # safe mode: no plan
            d = (Dispatch(Mode.SELF_CONSUME, True, 0.0, None)
                 if self.cfg[CONF_SAFE_MODE] == "SELF_CONSUME" else Dispatch(Mode.IDLE, False, 0.0, None))
        if s is None or d is None or self.follower is None:
            new = {"watts": None, "reason": "no plan"}
        else:
            imp = self._num(self.cfg.get(CONF_IMPORT_POWER), "power")
            exp = self._num(self.cfg.get(CONF_EXPORT_POWER), "power") or 0.0
            batt = self._battery_power()
            soc = self._soc_now()
            self._set_missing([n for n, v in (("grid meter", imp), ("battery power", batt), ("battery SOC", soc))
                               if v is None])
            if self.missing:
                # Cannot follow without the meter: idle rather than guess.
                new = {"watts": 0 if d.power_w else None,
                       "reason": f"{', '.join(self.missing)} unavailable: battery idle"}
            else:
                p1 = imp - exp
                self.shadow.add_grid_sample(dt_util.utcnow(), p1)
                sp = self.follower.update(d, p1, batt, soc)
                w = d.window
                reason = sp.reason
                if reason == "idle" and not d.follow and d.note and p1 < 0:
                    reason = "export_better"  # surplus goes to the grid on purpose (d.note says why)
                new = {"watts": round(sp.watts), "reason": reason, "p1_w": round(p1),
                       "battery_w": round(batt), "net_load_w": round(p1 + batt), "soc_kwh": round(soc, 3),
                       "limit_kwh": None if d.limit_kwh is None else round(d.limit_kwh, 2),
                       "dispatch": d.mode.value, "window": None if w is None else w.to_dict(),
                       # Only while there is a surplus now (net load < 0), not just because the sun is up.
                       "surplus": (d.note or None) if self._sun_up() and p1 + batt < 0 else None}
        changed = new != self.setpoint
        if changed:
            self.setpoint = new
        if self.cfg.get(CONF_OPERATING_MODE) == "active":
            before = self.control
            self._drive(new.get("watts"))
            # A read-back mismatch while the setpoint stays the same (idle) must show at once.
            changed = changed or self.control.get("state") != before.get("state") \
                or self.control.get("reason") != before.get("reason")
        if changed:
            async_dispatcher_send(self.hass, f"{SIGNAL_SETPOINT}_{self.config_entry.entry_id}")

    def apply_live_options(self, cfg: dict[str, Any]) -> None:
        self.cfg = dict(cfg)
        self.follower = None  # rebuilt with the new response profile on the next plan
        if self.spec is not None:
            self.follower = LoadFollower(self.spec, response_profile(self.cfg.get(CONF_RESPONSE, "balanced")))
        if self.cfg.get(CONF_OPERATING_MODE) != "active":
            self.control = {"state": "shadow", "reason": "shadow mode: nothing is written"}

    # ---------------------------------------------------------------- active control
    def active_check(self) -> str | None:
        """None if active control may run, else the reason it is refused."""
        if self.controller is None or not self.controller.units:
            return "no controllable battery (only Marstek via the fonske package is supported)"
        if len(self.controller.units) != len(self._batteries()):
            return "not every battery unit has control entities"
        missing = self.controller.missing_entities()
        if missing:
            return f"control entities missing: {', '.join(missing[:3])}"
        for st in self.hass.states.async_all("switch"):
            if st.entity_id.startswith(FOREIGN_WRITER_PREFIXES) and st.state == "on":
                return f"another controller is active ({st.entity_id}): single writer"
        return None

    def _ensure_controller(self) -> None:
        if self.controller is None:
            self.controller = MarstekController(self.hass, self._batteries())
        if self._unit_limits[0]:
            self.controller.set_limits(*self._unit_limits)

    @callback
    def _drive(self, watts: float | None) -> None:
        self._ensure_controller()
        refused = self.active_check()
        if refused:
            self.control = {"state": "refused", "reason": refused}
            return
        assert self.controller is not None
        bad = self.controller.verify()
        if watts is None:  # no setpoint (no plan, no meter): idle, never guess
            watts = 0.0
        if self.missing:
            self.control = {"state": "no_data", "reason": self.missing_text(), **self.controller.status()}
        else:
            self.control = {"state": "mismatch" if bad else "active", "reason": (
                f"read-back differs on {', '.join(bad)}: re-sent" if bad else "following plan"),
                **self.controller.status()}
        if self._control_busy:
            return
        self._control_busy = True

        async def run() -> None:
            try:
                await self.controller.apply(float(watts), force=bool(bad))
            finally:
                self._control_busy = False
        self.hass.async_create_task(run(), eager_start=True)

    def _sun_up(self) -> bool:
        """PV-surplus notes only make sense in daylight (sun.sun; without it: assume daylight)."""
        sun = self.hass.states.get("sun.sun")
        return sun is None or sun.state != "below_horizon"

    # ---------------------------------------------------------------- missing live data
    def missing_text(self) -> str:
        since = "" if self.missing_since is None else (
            " since " + dt_util.as_local(self.missing_since).strftime("%d %b %H:%M"))
        what = "battery idle (0 W), plan not executed" if self.cfg.get(CONF_OPERATING_MODE) == "active" \
            else "setpoint and measured savings not recorded"
        return f"{', '.join(self.missing)} unavailable{since}: {what}"

    @callback
    def _set_missing(self, missing: list[str]) -> None:
        """Track which live input is missing; notify after MISSING_NOTIFY_S, dismiss on recovery."""
        if missing == self.missing:
            return
        self.missing = missing
        if missing and self.missing_since is None:
            self.missing_since = dt_util.utcnow()
            self._missing_timer = async_call_later(self.hass, MISSING_NOTIFY_S, self._notify_missing)
        elif not missing:
            self.missing_since = None
            if self._missing_timer is not None:
                self._missing_timer()
                self._missing_timer = None
            if self._missing_notified:
                persistent_notification.async_dismiss(self.hass, self._notification_id)
                self._missing_notified = False

    @callback
    def _cancel_missing_timer(self) -> None:
        if self._missing_timer is not None:
            self._missing_timer()
            self._missing_timer = None

    @property
    def _notification_id(self) -> str:
        return f"{DOMAIN}_{self.config_entry.entry_id}_missing_data"

    @callback
    def _notify_missing(self, _now: datetime) -> None:
        self._missing_timer = None
        if not self.missing:
            return
        persistent_notification.async_create(
            self.hass, f"Powerplanner: {self.missing_text()}. Check the entities in the integration's "
            "settings (for a P1 meter also the reader or its network connection).",
            title="Powerplanner: live data missing", notification_id=self._notification_id)
        self._missing_notified = True

    async def async_stop_control(self, release: bool = False) -> None:
        """Leave the battery idle (forcible stop). release=True hands it back to its own mode."""
        if self.controller is None or not self.controller.units or self.controller.missing_entities():
            return
        if release:
            await self.controller.release()
        else:
            await self.controller.stop()
        self.control = {"state": "shadow", "reason": "released to the battery's own mode" if release
                        else "stopped: battery idle (forcible stop)", **self.controller.status()}

    def _soc_now(self) -> float | None:
        total = 0.0
        for b in self._batteries():
            pct = self._num(b.get("soc"))
            cap = self._num(b.get("capacity_entity"), "energy") or float(b.get("capacity_kwh") or 0)
            if pct is None or cap <= 0:
                return None
            total += pct / 100 * cap
        return total

    @callback
    def _on_tick(self, _now: datetime) -> None:
        self.hass.async_create_task(self.async_refresh(), eager_start=True)

    async def async_shutdown_store(self) -> None:
        await self._store.async_save(self._store_data())

    def _store_data(self) -> dict[str, Any]:
        t = self.tracker
        return {
            "shadow": self.shadow.to_list(),
            "shadow_counters": self.shadow.counters_state(),
            "days": self.days,
            "pv_history": self.pv_history.to_dict(),
            "tracker": None if t is None else {
                "eta_c": t.eta_c, "eta_d": t.eta_d, "energy_dc_kwh": t.energy_dc_kwh,
                "cost_eur": t.cost_eur, "estimated": self._tracker_estimated},
        }

    # ---------------------------------------------------------------- reading entities
    def _num(self, entity_id: str | None, kind: str | None = None) -> float | None:
        """Numeric state with unit conversion; holds the last valid value through short blips."""
        if not entity_id:
            return None
        now = dt_util.utcnow()
        st = self.hass.states.get(entity_id)
        value = None
        if st is not None and st.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN, ""):
            try:
                value = float(st.state)
            except ValueError:
                value = None
            if value is not None and kind:
                unit = st.attributes.get("unit_of_measurement")
                table = POWER_UNITS if kind == "power" else ENERGY_UNITS
                value *= table.get(unit, 1.0)
        if value is not None:
            self._last_valid[entity_id] = (value, now)
            return value
        last = self._last_valid.get(entity_id)
        if last and now - last[1] <= timedelta(minutes=VALUE_MAX_AGE_MINUTES):
            return last[0]
        return None

    def _timestamp(self, entity_id: str | None) -> datetime | None:
        if not entity_id:
            return None
        st = self.hass.states.get(entity_id)
        return dt_util.parse_datetime(st.state) if st is not None else None

    # ---------------------------------------------------------------- prices
    def _prices_cover_tomorrow(self, now: datetime) -> bool:
        return bool(self._prices) and self._prices[-1][0] + QUARTER >= local_midnight(now, self.tz, 2)

    def _need_price_fetch(self, now: datetime) -> bool:
        if not self._prices or self._prices_fetched is None:
            return True
        age = now - self._prices_fetched
        if age >= timedelta(minutes=PRICE_REFRESH_MINUTES):
            return True
        after_publication = now.astimezone(self.tz).hour >= PUBLISH_HOUR
        return (after_publication and not self._prices_cover_tomorrow(now)
                and age >= timedelta(minutes=PRICE_RETRY_MINUTES))

    async def _fetch_prices(self, now: datetime) -> None:
        src = self.cfg[CONF_PRICE_SOURCE]
        points: list[tuple[datetime, float]] = []
        try:
            if src == PRICE_SOURCE_TIBBER:
                for day in (0, 1):
                    start = local_midnight(now, self.tz, day)
                    resp = await self.hass.services.async_call(
                        "tibber", "get_prices", {"start": start.strftime("%Y-%m-%d %H:%M:%S")},
                        blocking=True, return_response=True)
                    try:
                        points += parse_tibber_get_prices(resp or {}, self.cfg.get(CONF_TIBBER_HOME) or None)
                    except ValueError as err:
                        if day == 0:
                            raise
                        _LOGGER.debug("no prices for tomorrow yet: %s", err)
            elif src == PRICE_SOURCE_ATTRIBUTES:
                st = self.hass.states.get(self.cfg[CONF_PRICE_ENTITY])
                if st is None:
                    raise ValueError("price entity not found")
                for key in (self.cfg[CONF_PRICE_ATTR_TODAY], self.cfg[CONF_PRICE_ATTR_TOMORROW]):
                    items = st.attributes.get(key) or []
                    points += parse_price_list(items)
            else:
                raise ValueError(f"unknown price source {src}")
        except (HomeAssistantError, ValueError, KeyError, TypeError) as err:
            self._price_error = f"price fetch failed: {err}"
            _LOGGER.warning(self._price_error)
            return
        if src == PRICE_SOURCE_ATTRIBUTES and self.cfg[CONF_PRICES_ARE] == "market":
            points = [(t, self.tariff.import_price(p, t)) for t, p in points]
        q = to_quarters(sorted(dict(points).items()))
        if q:
            self._prices = q
            self._prices_fetched = now
            self._price_error = None

    # ---------------------------------------------------------------- load profile
    async def _refresh_profile(self, now: datetime) -> None:
        if self._profile_at and now - self._profile_at < timedelta(hours=PROFILE_REFRESH_HOURS):
            return
        self._profile_at = now
        imp_ids = self.cfg.get(CONF_IMPORT_COUNTERS) or []
        if not imp_ids:
            self._profile = None
            return
        exp_ids = self.cfg.get(CONF_EXPORT_COUNTERS) or []
        chg_ids, dis_ids = self._counter_ids()
        ids = set(imp_ids) | set(exp_ids) | set(chg_ids) | set(dis_ids)
        start = local_midnight(now, self.tz, -LOAD_PROFILE_DAYS).astimezone(timezone.utc)
        end = local_midnight(now, self.tz).astimezone(timezone.utc)
        try:
            stats = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period, self.hass, start, end, ids, "hour", None, {"change"})
        except Exception as err:  # noqa: BLE001 - recorder errors must not stop planning
            _LOGGER.warning("load statistics unavailable: %s", err)
            self._profile = None
            return

        def series(entity_ids: list[str]) -> dict[datetime, float]:
            out: dict[datetime, float] = {}
            for eid in entity_ids:
                for row in stats.get(eid, []):
                    if row.get("change") is None:
                        continue
                    t = datetime.fromtimestamp(row["start"], timezone.utc)
                    out[t] = out.get(t, 0.0) + max(float(row["change"]), 0.0)
            return out

        imp = series(imp_ids)
        if len({t for t in imp}) < 24 * 2:
            self._profile = None
            return
        hourly = net_load_hourly(imp, series(exp_ids), series(chg_ids), series(dis_ids))
        # Estimated load = net load + the PV forecast logged for those hours; the PV forecast of the
        # plan horizon is subtracted once, in build_intervals (core/forecast.py, v2).
        self._profile = build_load_profile(estimated_load_hourly(hourly, self.pv_history.hourly()),
                                           self.tz, method=LIVE_PROFILE)

    # ---------------------------------------------------------------- standby drain
    async def _refresh_standby(self, now: datetime) -> None:
        """Measure each unit's self-consumption from idle SOC drift in the recorder history.

        Units are summed (one virtual battery); a unit without a usable estimate contributes
        nothing, and the attribute says so. Recorder errors keep the previous estimate.
        """
        if self._standby_at and now - self._standby_at < timedelta(hours=PROFILE_REFRESH_HOURS):
            return
        self._standby_at = now
        start = now - timedelta(days=PROFILE_DAYS)
        total = hours = 0.0
        stretches = 0
        units: list[dict[str, Any]] = []
        for b in self._batteries():
            soc_id, pw_id = b.get("soc"), b.get("power")
            cap = self._num(b.get("capacity_entity"), "energy") or float(b.get("capacity_kwh") or 0)
            if not soc_id or not pw_id or cap <= 0:
                units.append({"name": b.get("name"), "watts": None, "note": "no SOC/power entity"})
                continue
            try:
                hist = await get_instance(self.hass).async_add_executor_job(
                    self._history, start, now, [soc_id, pw_id])
            except Exception as err:  # noqa: BLE001 - recorder errors must not stop planning
                _LOGGER.debug("standby history unavailable: %s", err)
                return

            def series(eid: str, scale: float) -> list[tuple[datetime, float | None]]:
                out = []
                for st in hist.get(eid, []):
                    try:
                        out.append((st.last_changed, float(st.state) * scale))
                    except (TypeError, ValueError):
                        out.append((st.last_changed, None))
                return out

            floor = cap * float(self.cfg[CONF_MIN_SOC]) / 100
            cur = self.hass.states.get(pw_id)
            unit = cur.attributes.get("unit_of_measurement", "W") if cur else "W"
            est = estimate_standby_w(series(soc_id, cap / 100), series(pw_id, POWER_UNITS.get(unit, 1.0)),
                                     floor, end=now)
            units.append({"name": b.get("name"), "watts": None if est is None else round(est.watts, 1),
                          "idle_hours": None if est is None else round(est.hours, 1),
                          "stretches": None if est is None else est.stretches})
            if est is not None:
                total += est.watts
                hours += est.hours
                stretches += est.stretches
        self._standby_units = units
        self._standby = StandbyEstimate(total, hours, stretches) if hours > 0 else None
        await self._refresh_efficiency(now)

    async def _refresh_efficiency(self, now: datetime) -> None:
        """Round-trip efficiency from counter and SOC history (core/efficiency.py), all units summed.

        The standby drain subtracted is the one the planner uses, so losses are counted once.
        """
        start = now - timedelta(days=EFFICIENCY_DAYS)
        ch = dis = e0 = e1 = 0.0
        res = 0.0
        t_first: datetime | None = None
        unit_hours: list[float] = []
        for b in self._batteries():
            ids = [b.get("soc"), b.get("charge_counter"), b.get("discharge_counter")]
            cap = self._num(b.get("capacity_entity"), "energy") or float(b.get("capacity_kwh") or 0)
            if not all(ids) or cap <= 0:
                self._eta, self._eta_note = None, "needs SOC and both lifetime counters per unit"
                return
            try:
                hist = await get_instance(self.hass).async_add_executor_job(self._history, start, now, ids)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("efficiency history unavailable: %s", err)
                return
            ser = []
            for eid in ids:
                pts = []
                for st in hist.get(eid, []):
                    try:
                        pts.append((max(st.last_changed, start), float(st.state)))
                    except (TypeError, ValueError):
                        continue
                if len(pts) < 2:
                    self._eta, self._eta_note = None, "not enough history yet"
                    return
                ser.append(pts)
            soc, cc, dc = ser
            for pts in (cc, dc):
                if any(b2 < a2 - 0.01 for (_, a2), (_, b2) in zip(pts, pts[1:])):
                    self._eta, self._eta_note = None, "lifetime counter went down (reset?): skipped"
                    return
            # Only between two arrivals at full charge: the BMS re-calibrates its SOC there.
            win = full_charge_window(soc)
            if win is None:
                self._eta, self._eta_note = None, (f"needs two full charges (100 %) in the last "
                                                   f"{EFFICIENCY_DAYS} days per unit")
                return
            t0, t1 = win

            def at(pts: list[tuple[datetime, float]], t: datetime) -> float:
                v = pts[0][1]
                for ts, x in pts:
                    if ts > t:
                        break
                    v = x
                return v

            ch += at(cc, t1) - at(cc, t0)
            dis += at(dc, t1) - at(dc, t0)
            e0 += at(soc, t0) / 100 * cap
            e1 += at(soc, t1) / 100 * cap
            unit_hours.append((t1 - t0).total_seconds() / 3600)
            t_first = t0 if t_first is None else min(t_first, t0)
            steps = [abs(b2 - a2) for (_, a2), (_, b2) in zip(soc, soc[1:]) if abs(b2 - a2) > 1e-6]
            res += min(min(steps) if steps else 1.0, 1.0) / 100 * cap  # SOC step, at most 1 %
        if t_first is None:
            self._eta, self._eta_note = None, "no battery"
            return
        # Units have their own windows: the summed drain is standby/unit x the sum of unit hours.
        hours = sum(unit_hours) / len(unit_hours)
        sb = self._standby.watts if self._standby else 0.0
        est = measure_eta_rt(ch, dis, e0, e1, hours, standby_w=sb,
                             standby_uncertainty_w=1.5 * len(self._batteries()) if self._standby else 0.0,
                             soc_resolution_kwh=res)
        self._eta = est
        self._eta_note = est.note if est else "no charging in the window yet"

    def _history(self, start: datetime, end: datetime, entity_ids: list[str]) -> dict[str, list[Any]]:
        out: dict[str, list[Any]] = {}
        for eid in entity_ids:
            out.update(state_changes_during_period(self.hass, start, end, eid, no_attributes=True,
                                                   include_start_time_state=True))
        return out

    # ---------------------------------------------------------------- PV forecast
    def _pv_forecast(self, now: datetime, quarters: list[datetime]) -> tuple[dict[datetime, float], float | None, float | None, float]:
        lat, lon = self.hass.config.latitude, self.hass.config.longitude
        today_q = [q for q in quarters if q < local_midnight(now, self.tz, 1)]
        tomorrow_q = [q for q in quarters if q >= local_midnight(now, self.tz, 1)]
        remaining = self._num(self.cfg.get(CONF_SOLAR_TODAY_REMAINING), "energy")
        tomorrow = self._num(self.cfg.get(CONF_SOLAR_TOMORROW), "energy")
        pv: dict[datetime, float] = {}
        for qs, total, peak_key, day in ((today_q, remaining, CONF_SOLAR_PEAK_TODAY, 0),
                                         (tomorrow_q, tomorrow, CONF_SOLAR_PEAK_TOMORROW, 1)):
            if not qs or not total:
                continue
            shift = timedelta(0)
            peak = self._timestamp(self.cfg.get(peak_key))
            if peak is not None:
                noon = solar_noon(local_midnight(now, self.tz, day), lat, lon)
                shift = max(min(peak - noon, timedelta(hours=3)), timedelta(hours=-3))
            pv.update(dict(spread_total(total, qs, lat, lon, shift)))
        p90 = sum(v for _, v in p90_from_p50(list(pv.items()), self.cfg[CONF_PV_P90_FRACTION]))
        return pv, remaining, tomorrow, p90

    # ---------------------------------------------------------------- battery
    def _batteries(self) -> list[dict[str, Any]]:
        return list(self.cfg.get(CONF_BATTERIES) or [])

    def _battery_spec(self, state: PlannerState) -> tuple[BatterySpec, float] | None:
        """One virtual battery: capacities, energies and power limits of all units summed."""
        cfg = self.cfg
        units = self._batteries()
        if not units:
            state.warnings.append("no battery configured")
            return None
        cap = soc_kwh = max_c = max_d = 0.0
        per_unit = []
        for b in units:
            soc_pct = self._num(b.get("soc"))
            ucap = self._num(b.get("capacity_entity"), "energy") or float(b.get("capacity_kwh") or 0)
            if soc_pct is None or ucap <= 0:
                state.warnings.append(f"{b.get('name', 'battery')}: SOC or capacity unavailable")
                return None
            uc = self._num(b.get("max_charge_entity"), "power")
            ud = self._num(b.get("max_discharge_entity"), "power")
            uc = float(b.get("max_charge_w") or DEFAULTS[CONF_MAX_CHARGE_W]) if uc is None else uc
            ud = float(b.get("max_discharge_w") or DEFAULTS[CONF_MAX_DISCHARGE_W]) if ud is None else ud
            cap += ucap
            soc_kwh += soc_pct / 100 * ucap
            max_c += uc
            max_d += ud
            per_unit.append({"name": b.get("name"), "soc_pct": soc_pct, "capacity_kwh": ucap,
                             "max_charge_w": uc, "max_discharge_w": ud})
        self._unit_limits = ([u["max_charge_w"] for u in per_unit], [u["max_discharge_w"] for u in per_unit])
        wear = float(cfg[CONF_WEAR_CT]) / 100
        purchase, cycles = cfg.get(CONF_PURCHASE_PRICE), cfg.get(CONF_WARRANTY_CYCLES)
        eta_set = float(cfg[CONF_ETA_RT])
        eta = eta_set
        source = "setting"
        if cfg.get(CONF_ETA_SOURCE, "measured") == "manual":
            source = "setting (manual)"
        elif self._eta is not None and self._eta.usable:
            eta, source = round(self._eta.eta_rt, 3), "measured"
        m = self._eta
        state.eta_info = {
            "source": source, "setting_pct": round(eta_set * 100, 1),
            "measured_pct": None if m is None else round(m.eta_rt * 100, 1),
            "measured_range_pct": None if m is None else [round(m.lo * 100, 1), round(m.hi * 100, 1)],
            "measured_note": self._eta_note,
            "window_days": None if m is None else round(m.hours / 24, 1),
            "charged_kwh": None if m is None else round(m.charged_kwh, 2),
            "discharged_kwh": None if m is None else round(m.discharged_kwh, 2),
            "standby_drain_kwh": None if m is None else round(m.drain_kwh, 2)}
        if purchase and cycles:
            wear = wear_from_purchase(float(purchase), float(cycles), cap, float(cfg[CONF_DOD]), eta ** 0.5)
        spec = BatterySpec(capacity_kwh=cap, min_soc=float(cfg[CONF_MIN_SOC]) / 100,
                           max_soc=float(cfg[CONF_MAX_SOC]) / 100, max_charge_w=max_c,
                           max_discharge_w=max_d, eta_rt=eta, wear_eur_per_kwh=wear,
                           standby_w=self._standby.watts if self._standby else 0.0)
        soc_kwh = min(max(soc_kwh, spec.e_min), spec.e_max)
        state.battery = {"soc_pct": round(soc_kwh / cap * 100, 1), "max_charge_w": max_c,
                         "max_discharge_w": max_d, "capacity_kwh": cap, "min_soc_pct": cfg[CONF_MIN_SOC],
                         "power_w": self._battery_power(), "units": per_unit}
        state.wear_ct = round(wear * 100, 2)
        state.standby_w = round(spec.standby_w, 1)
        state.standby_info = {
            "source": "measured: SOC drift while idle, last %d days" % PROFILE_DAYS if self._standby
            else "not measured yet (needs >= 6 h idle above the floor); planned with 0 W",
            "idle_hours": round(self._standby.hours, 1) if self._standby else 0.0,
            "stretches": self._standby.stretches if self._standby else 0,
            "kwh_per_day": round(spec.standby_w * 24 / 1000, 3),
            "units": self._standby_units,
            "note": "above the floor from stored energy; at the floor recharged from the grid"}
        state.eta_rt = eta
        return spec, soc_kwh

    def _battery_power(self) -> float | None:
        total = 0.0
        for b in self._batteries():
            p = self._num(b.get("power"), "power")
            if p is None:
                return None
            total += -p if b.get("invert") else p
        return total

    def _counter_ids(self) -> tuple[list[str], list[str]]:
        units = self._batteries()
        return ([b["charge_counter"] for b in units if b.get("charge_counter")],
                [b["discharge_counter"] for b in units if b.get("discharge_counter")])

    def _counters(self) -> tuple[float | None, float | None]:
        """Summed lifetime counters; None unless every unit has both."""
        units = self._batteries()
        chg_ids, dis_ids = self._counter_ids()
        if not units or len(chg_ids) != len(units) or len(dis_ids) != len(units):
            return None, None
        c = [self._num(e, "energy") for e in chg_ids]
        d = [self._num(e, "energy") for e in dis_ids]
        if any(v is None for v in c + d):
            return None, None
        return sum(c), sum(d)

    def _grid_totals(self) -> tuple[float | None, float | None]:
        """Grid meter registers (kWh) summed over tariffs; None unless every register reads."""
        imp_ids = self.cfg.get(CONF_IMPORT_COUNTERS) or []
        exp_ids = self.cfg.get(CONF_EXPORT_COUNTERS) or []
        if not imp_ids:
            return None, None
        i = [self._num(e, "energy") for e in imp_ids]
        x = [self._num(e, "energy") for e in exp_ids]
        if any(v is None for v in i + x):
            return None, None
        return sum(i), sum(x)

    # ---------------------------------------------------------------- realised savings
    def _update_days(self, now: datetime, state: PlannerState) -> None:
        """Day summaries: today (running) and yesterday; every logged day once after start-up."""
        if self.spec is None:
            return
        wear = self.spec.wear_eur_per_kwh
        today = local_midnight(now, self.tz)
        offsets = [0, -1]
        if not self._days_seeded and self.shadow.entries:
            first = datetime.fromisoformat(self.shadow.entries[0].start)
            offsets = list(range(0, -((today - local_midnight(first, self.tz)).days + 1), -1))
            self._days_seeded = True
        stored = {d["date"]: d for d in self.days}
        fresh = []
        for off in offsets:
            start, end = local_midnight(now, self.tz, off), local_midnight(now, self.tz, off + 1)
            old = stored.get(start.date().isoformat())
            if off < 0 and old is not None and old.get("score_pct") is not None:
                continue  # a finished day with its hindsight result does not change any more
            nxt = next((e.soc_kwh for e in self.shadow.entries
                        if datetime.fromisoformat(e.start) == end and e.soc_kwh is not None), None)
            soc_end = state.soc_kwh if off == 0 else nxt
            fresh.append(day_summary(self.shadow.entries, start, end, wear,
                                     battery=None if off == 0 else self.spec, soc_end_kwh=soc_end))
        self.days = merge_days(self.days, [d for d in fresh if d["quarters"] > 0])

    # ---------------------------------------------------------------- stored cost
    def _update_tracker(self, spec: BatterySpec, soc_kwh: float, p_imp: float, p_exp: float) -> None:
        chg, dis = self._counters()
        above_floor = max(soc_kwh - spec.e_min, 0.0)
        if self.tracker is None:
            self.tracker = StoredCostTracker.with_initial(spec.eta_rt, above_floor, p_imp / spec.eta_rt)
            self._tracker_estimated = True
        if chg is not None and dis is not None:
            if self._tracker_counters is not None:
                dc = max(chg - self._tracker_counters[0], 0.0)
                dd = max(dis - self._tracker_counters[1], 0.0)
                exporting = (self._num(self.cfg.get(CONF_EXPORT_POWER), "power") or 0.0) > 0
                # Without PV actual: charging while exporting is counted as PV (opportunity cost p_exp).
                self.tracker.charge(dc, p_exp if exporting else p_imp)
                self.tracker.discharge(dd)
            self._tracker_counters = (chg, dis)
        # Drift correction against the measured SOC: keep the average cost, fix the amount.
        t = self.tracker
        if abs(t.energy_dc_kwh - above_floor) > 0.25:
            avg = t.cost_eur / t.energy_dc_kwh if t.energy_dc_kwh > 1e-6 else p_imp / spec.eta_rt * t.eta_d
            t.energy_dc_kwh = above_floor
            t.cost_eur = avg * above_floor

    # ---------------------------------------------------------------- main update
    async def _async_update_data(self) -> PlannerState:
        now = dt_util.utcnow()
        state = PlannerState(updated=now, mode=self.cfg[CONF_SAFE_MODE],
                             operating_mode=self.cfg.get(CONF_OPERATING_MODE, "shadow"))
        if self._need_price_fetch(now):
            await self._fetch_prices(now)
        await self._refresh_profile(now)
        await self._refresh_standby(now)

        prices = [p for p in self._prices if p[0] + QUARTER > now]
        if self._price_error:
            state.warnings.append(self._price_error)
        if not prices:
            state.explanation = "no current price series: plan skipped, safe mode " + state.mode
            self._shadow_tick(now, state)
            return state
        state.prices_until = prices[-1][0] + QUARTER

        bat = self._battery_spec(state)
        if bat is None:
            state.explanation = "battery state unavailable: plan skipped, safe mode " + state.mode
            self._shadow_tick(now, state)
            return state
        spec, soc_kwh = bat
        state.soc_kwh = round(soc_kwh, 3)

        quarters = [t for t, _ in prices]
        pv, pv_today, pv_tomorrow, pv_p90 = self._pv_forecast(now, quarters)
        state.pv_today_kwh, state.pv_tomorrow_kwh, state.pv_p90_horizon_kwh = pv_today, pv_tomorrow, round(pv_p90, 2)
        state.pv_p50_horizon_kwh = round(sum(pv.values()), 2)
        mode = self.cfg[CONF_TARIFF_MODE]
        p_exp = export_prices(prices, self.tariff, "tariff" if mode.startswith("nl_") else mode)
        fallback_kwh = float(self.cfg[CONF_FALLBACK_LOAD_W]) / 1000 * 0.25
        intervals = build_intervals(prices, p_exp, self.tz, self._profile, fallback_kwh, pv,
                                    float(self.cfg[CONF_PV_P90_FRACTION]))
        state.load_source = (f"net-load profile, median of {self._profile.days} days"
                             if self._profile else f"fallback {self.cfg[CONF_FALLBACK_LOAD_W]:.0f} W (no history)")

        pcfg = PlannerConfig(min_margin_eur_per_kwh=float(self.cfg[CONF_MIN_MARGIN_CT]) / 100)
        state.min_margin_ct = float(self.cfg[CONF_MIN_MARGIN_CT])
        try:
            result: Plan = await self.hass.async_add_executor_job(run_plan, intervals, spec, soc_kwh, pcfg)
        except ValueError as err:
            state.warnings.append(f"planner input rejected: {err}")
            state.explanation = "planner could not run: safe mode " + state.mode
            self._shadow_tick(now, state)
            return state

        cur = result.quarters[0]
        state.plan, state.current = result, cur
        state.intervals = intervals
        state.plan_mode = cur.mode.value
        state.windows = windows(result, intervals, spec, pcfg.min_margin_eur_per_kwh,
                                float(self.cfg[CONF_WINDOW_TOL_CT]) / 100)
        d = dispatch_for(result, state.windows, 0, spec, intervals, pcfg.min_margin_eur_per_kwh)
        state.dispatch = d
        state.mode, state.power_w, state.reason = d.mode.value, round(d.power_w), cur.reason
        state.explanation = cur.explanation
        if d.window is None and d.note and self._sun_up():
            state.explanation = f"{cur.explanation}. {d.note}"
        if d.window is not None:
            w = d.window
            span = f"{w.start.astimezone(self.tz):%H:%M}-{w.end.astimezone(self.tz):%H:%M}"
            if w.kind == "discharge":
                state.reason = reasons.DISCHARGE_PEAK
                state.explanation = (f"discharge window {span} (import >= {w.threshold_eur * 100:.1f} ct): "
                                     f"follow household load up to {d.power_w:.0f} W, keep >= "
                                     f"{w.limit_kwh:.2f} kWh. Plan: {cur.explanation}")
            else:
                state.reason = reasons.ABSORB_PV_BEFORE_DEARER
                state.explanation = (f"absorb window {span} (export <= {w.threshold_eur * 100:.1f} ct): "
                                     f"charge from PV surplus only, up to {w.limit_kwh:.2f} kWh. "
                                     f"Plan: {cur.explanation}")
        if self.spec != spec or self.follower is None:
            self.spec, self.follower = spec, LoadFollower(spec, response_profile(self.cfg.get(CONF_RESPONSE, "balanced")))
        state.horizon_end = result.quarters[-1].start + QUARTER
        state.stored_value_ct = round(cur.stored_value_eur_per_kwh * 100, 1)
        state.terminal_value_ct = round(result.terminal_value_eur_per_kwh * 100, 1)
        state.margin_now_ct = None if cur.margin_eur_per_kwh is None else round(cur.margin_eur_per_kwh * 100, 1)
        state.expected_savings_eur = round(result.savings_eur, 3)

        self._update_tracker(spec, soc_kwh, prices[0][1], p_exp[0])
        if self.tracker and self.tracker.deliverable_kwh > 0.05:
            state.stored_cost_ct = round(self.tracker.eur_per_deliverable_kwh * 100, 1)
        chg, dis = self._counters()
        if chg and dis:
            state.eta_measured_uncorrected = round(dis / chg, 3)
        self._shadow_tick(now, state)
        return state

    def _shadow_tick(self, now: datetime, state: PlannerState) -> None:
        q = now.replace(minute=now.minute - now.minute % 15, second=0, microsecond=0)
        chg, dis = self._counters()
        if not self.shadow.entries or self.shadow.entries[-1].start != q.isoformat():
            self.shadow.close_quarter(chg, dis, *self._grid_totals(), soc_end_kwh=state.soc_kwh,
                                      eta_c=self.spec.eta_c if self.spec else 0.93)
            price = self._prices_at(q)
            cur, d = state.current, state.dispatch
            iv = next((i for i in state.intervals if i.start == q), None)
            if iv is not None:
                self.pv_history.record(q, iv.pv_kwh)
                self.pv_history.prune(now, LOAD_PROFILE_DAYS + 1)
            self.shadow.open_quarter(
                q, state.mode, state.power_w, price if price is not None else 0.0,
                reason=state.reason, dp_power_w=None if cur is None else cur.power_w,
                price_exp=None if iv is None else iv.p_exp,
                value_eur=None if cur is None else cur.stored_value_eur_per_kwh,
                soc_kwh=state.soc_kwh,
                window=None if d is None or d.window is None else d.window.kind,
                forecast_load_kwh=None if iv is None else iv.load_kwh,
                forecast_pv_kwh=None if iv is None else iv.pv_kwh)
        state.shadow_summary = self.shadow.summary()
        if self.missing:
            state.warnings.append(self.missing_text())
        try:
            self._update_days(now, state)
        except Exception as err:  # noqa: BLE001 - a reporting error must not stop planning
            _LOGGER.warning("savings summary failed: %s", err)
        self._store.async_delay_save(self._store_data, 60)

    def _prices_at(self, q: datetime) -> float | None:
        for t, p in self._prices:
            if t == q:
                return p
        return None
