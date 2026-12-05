"""Sizing mode (no battery yet): read hourly history from the recorder, run core/sizing.py.

Thin HA layer. Sources:
  - Tibber statistics: tibber:energy_consumption/_totalcost/_production_<home> (hourly, imported by
    the Tibber integration, up to 5 years back). Price = cost / consumption.
  - Meter statistics: grid import/export counters (hourly change) + the mean of an all-in import
    price sensor (needs long-term statistics, state_class measurement).
The simulation runs in an executor thread (minutes per unit count and rule set), at start-up when
no result is stored or the last one is older than SIZING_RERUN_DAYS, weekly, and on the button.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (CONF_ENERGY_TAX_2027_CT, CONF_ENERGY_TAX_CT, CONF_EXPORT_COUNTERS, CONF_EXPORT_FEE_CT,
                    CONF_EXPORT_VAT, CONF_IMPORT_COUNTERS, CONF_MAX_UNITS, CONF_PRICE_STAT_ENTITY,
                    CONF_PURCHASE_FEE_CT, CONF_SIZING_SOURCE, CONF_TIBBER_STAT_HOME, CONF_UNIT_CHARGE_W,
                    CONF_UNIT_CYCLES, CONF_UNIT_DISCHARGE_W, CONF_UNIT_DOD, CONF_UNIT_ETA, CONF_UNIT_KWH,
                    CONF_UNIT_PRICE, CONF_UNIT_STANDBY_W, CONF_UNIT_YEARS, CONF_VAT_PCT, DEFAULTS, DOMAIN,
                    SIZING_DEFAULTS, SIZING_HISTORY_DAYS, SIZING_RERUN_DAYS, SIZING_SOURCE_TIBBER,
                    STORAGE_VERSION)
from .core.sizing import BatteryType, hourly_rows, size, tibber_hourly

_LOGGER = logging.getLogger(__name__)


class SizingCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Holds the last sizing result; `async_run()` recomputes it."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=f"{DOMAIN} sizing", config_entry=entry)
        self.cfg: dict[str, Any] = {**DEFAULTS, **SIZING_DEFAULTS, **entry.data, **entry.options}
        self.tz = dt_util.get_time_zone(hass.config.time_zone)
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.status = "idle"   # idle | running | error
        self.progress = ""
        self.error: str | None = None
        self.data = {}

    async def async_load(self) -> None:
        stored = await self._store.async_load() or {}
        self.data = stored.get("result") or {}

    async def _async_update_data(self) -> dict[str, Any]:
        return self.data  # results change only through async_run()

    @callback
    def start_schedule(self) -> None:
        self.config_entry.async_on_unload(async_track_time_interval(
            self.hass, self._on_interval, timedelta(days=SIZING_RERUN_DAYS)))
        done = self.data.get("computed_at")
        stale = done is None or dt_util.utcnow() - datetime.fromisoformat(done) > timedelta(days=SIZING_RERUN_DAYS)
        if stale:
            self.config_entry.async_create_background_task(self.hass, self.async_run(), f"{DOMAIN} sizing")

    @callback
    def _on_interval(self, _now: datetime) -> None:
        self.config_entry.async_create_background_task(self.hass, self.async_run(), f"{DOMAIN} sizing")

    def battery_type(self) -> BatteryType:
        c = self.cfg
        return BatteryType(price_eur=float(c[CONF_UNIT_PRICE]), capacity_kwh=float(c[CONF_UNIT_KWH]),
                           charge_w=float(c[CONF_UNIT_CHARGE_W]), discharge_w=float(c[CONF_UNIT_DISCHARGE_W]),
                           cycles=float(c[CONF_UNIT_CYCLES]), dod=float(c[CONF_UNIT_DOD]) / 100,
                           calendar_years=float(c[CONF_UNIT_YEARS]), eta_rt=float(c[CONF_UNIT_ETA]),
                           standby_w=float(c[CONF_UNIT_STANDBY_W]))

    def tariff(self) -> dict[str, Any]:
        c = self.cfg
        return {"energy_tax": float(c[CONF_ENERGY_TAX_CT]) / 100,
                "energy_tax_2027": float(c[CONF_ENERGY_TAX_2027_CT]) / 100,
                "purchase_fee": float(c[CONF_PURCHASE_FEE_CT]) / 100, "vat": float(c[CONF_VAT_PCT]) / 100,
                "export_vat": bool(c[CONF_EXPORT_VAT]), "export_fee": float(c[CONF_EXPORT_FEE_CT]) / 100}

    # ---------------------------------------------------------------- history
    async def _statistics(self, ids: list[str], kind: str) -> dict[str, list[dict]]:
        end = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        start = end - timedelta(days=SIZING_HISTORY_DAYS)
        return await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, start, end, set(ids), "hour", None, {kind})

    @staticmethod
    def _series(stats: dict[str, list[dict]], ids: list[str], kind: str) -> dict[datetime, float]:
        out: dict[datetime, float] = {}
        for sid in ids:
            for row in stats.get(sid, []):
                v = row.get(kind)
                if v is None:
                    continue
                t = datetime.fromtimestamp(row["start"], timezone.utc)
                out[t] = out.get(t, 0.0) + (max(float(v), 0.0) if kind == "change" else float(v))
        return out

    async def _history(self) -> tuple[dict, dict, dict, str]:
        """(import kWh, export kWh, all-in import price) per UTC hour, and a source description."""
        c = self.cfg
        if c[CONF_SIZING_SOURCE] == SIZING_SOURCE_TIBBER:
            home = c[CONF_TIBBER_STAT_HOME]
            ids = {k: f"tibber:energy_{k}_{home}" for k in ("consumption", "totalcost", "production", "profit")}
            stats = await self._statistics(list(ids.values()), "change")
            cons = self._series(stats, [ids["consumption"]], "change")
            cost = self._series(stats, [ids["totalcost"]], "change")
            prod = self._series(stats, [ids["production"]], "change")
            profit = self._series(stats, [ids["profit"]], "change")
            return (cons, prod, tibber_hourly(cons, cost, prod, profit),
                    "Tibber statistics (cost / consumption per hour; profit / production in feed-in hours)")
        imp_ids, exp_ids = list(c.get(CONF_IMPORT_COUNTERS) or []), list(c.get(CONF_EXPORT_COUNTERS) or [])
        counters = await self._statistics(imp_ids + exp_ids, "change")
        prices = await self._statistics([c[CONF_PRICE_STAT_ENTITY]], "mean")
        price = self._series(prices, [c[CONF_PRICE_STAT_ENTITY]], "mean")
        return (self._series(counters, imp_ids, "change"), self._series(counters, exp_ids, "change"), price,
                "meter counters + price sensor statistics (hourly mean)")

    # ---------------------------------------------------------------- run
    @callback
    def _set_progress(self, text: str) -> None:
        self.progress = text
        self.async_update_listeners()

    async def async_run(self) -> None:
        if self.status == "running":
            return
        self.status, self.error = "running", None
        self._set_progress("reading history")
        try:
            imp, exp, price, source = await self._history()
            rows, skipped = await self.hass.async_add_executor_job(hourly_rows, imp, exp, price)
            bt, tariff, n = self.battery_type(), self.tariff(), int(self.cfg[CONF_MAX_UNITS])

            def progress(text: str) -> None:
                self.hass.loop.call_soon_threadsafe(self._set_progress, text)

            def work() -> dict:
                return size(rows, bt, n, tariff=tariff, tz=self.tz, progress=progress)

            if not rows:
                result: dict[str, Any] = {"error": "no hourly history with both energy and price found",
                                          "scenarios": {}, "recommended_units": {}}
            else:
                result = await self.hass.async_add_executor_job(work)
            result.update({"computed_at": dt_util.utcnow().isoformat(), "source": source,
                           "hours_without_price": skipped})
            self.status = "error" if result.get("error") else "idle"
            self.error = result.get("error")
            await self._store.async_save({"result": result})
            self.progress = ""
            self.async_set_updated_data(result)
        except Exception as err:  # noqa: BLE001 - report on the sensor, never crash HA
            _LOGGER.exception("battery sizing failed")
            self.status, self.error, self.progress = "error", str(err), ""
            self.async_update_listeners()
