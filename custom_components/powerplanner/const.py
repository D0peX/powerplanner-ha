"""Constants for the powerplanner integration (HA layer)."""

from __future__ import annotations

DOMAIN = "powerplanner"
STORAGE_VERSION = 1

# Price source
CONF_PRICE_SOURCE = "price_source"
PRICE_SOURCE_TIBBER = "tibber_action"
PRICE_SOURCE_ATTRIBUTES = "sensor_attributes"
CONF_TIBBER_HOME = "tibber_home"
CONF_PRICE_ENTITY = "price_entity"
CONF_PRICE_ATTR_TODAY = "price_attr_today"
CONF_PRICE_ATTR_TOMORROW = "price_attr_tomorrow"
CONF_PRICES_ARE = "prices_are"          # "all_in" | "market"
CONF_EXPORT_MODE = "export_mode"        # v1 only (migrated to CONF_TARIFF_MODE)

# Tariff (v2)
CONF_TARIFF_MODE = "tariff_mode"        # nl_auto | nl_no_netting | equal | zero
TARIFF_MODES = ["nl_auto", "nl_no_netting", "equal", "zero"]
CONF_ENERGY_TAX_CT = "energy_tax_ct"    # excl. VAT, until 31 Dec 2026
CONF_ENERGY_TAX_2027_CT = "energy_tax_2027_ct"  # excl. VAT, from 1 Jan 2027
CONF_PURCHASE_FEE_CT = "purchase_fee_ct"
CONF_VAT_PCT = "vat_pct"
CONF_EXPORT_VAT = "export_vat"
CONF_EXPORT_FEE_CT = "export_fee_ct"

# Presets chosen in the first step (v2)
CONF_BATTERIES = "batteries"            # list of battery dicts (see connectors/presets.py)
CONF_BATTERY_PRESET = "battery_preset"  # list: marstek units and/or "manual"
CONF_METER_PRESET = "meter_preset"      # dsmr | manual | none
CONF_SOLAR_PRESET = "solar_preset"      # forecast_solar | manual | none

# Battery connector (entities)
CONF_SOC_ENTITY = "soc_entity"
CONF_POWER_ENTITY = "battery_power_entity"
CONF_POWER_INVERT = "battery_power_invert"
CONF_CAPACITY_KWH = "capacity_kwh"
CONF_MAX_CHARGE_ENTITY = "max_charge_entity"
CONF_MAX_DISCHARGE_ENTITY = "max_discharge_entity"
CONF_MAX_CHARGE_W = "max_charge_w"
CONF_MAX_DISCHARGE_W = "max_discharge_w"
CONF_MIN_SOC = "min_soc_pct"
CONF_MAX_SOC = "max_soc_pct"
CONF_CHARGE_COUNTER = "battery_charge_counter"
CONF_DISCHARGE_COUNTER = "battery_discharge_counter"

# Grid meter
CONF_IMPORT_POWER = "grid_import_power_entity"
CONF_EXPORT_POWER = "grid_export_power_entity"
CONF_IMPORT_COUNTERS = "grid_import_counters"
CONF_EXPORT_COUNTERS = "grid_export_counters"

# Solar forecast
CONF_SOLAR_TODAY_REMAINING = "solar_today_remaining_entity"
CONF_SOLAR_TOMORROW = "solar_tomorrow_entity"
CONF_SOLAR_PEAK_TODAY = "solar_peak_today_entity"
CONF_SOLAR_PEAK_TOMORROW = "solar_peak_tomorrow_entity"
CONF_PV_P90_FRACTION = "pv_p90_fraction"
CONF_OPERATING_MODE = "operating_mode"   # shadow | active
CONF_RESPONSE = "controller_response"    # aggressive | balanced | smooth
CONF_WINDOW_TOL_CT = "window_tol_ct"     # price tolerance that widens a window (follow the load)

# Economics / planner knobs (CLAUDE.md section 9)
CONF_ETA_RT = "eta_rt"
CONF_ETA_SOURCE = "efficiency_source"  # measured (fallback: eta_rt) | manual
CONF_WEAR_CT = "wear_ct"
CONF_PURCHASE_PRICE = "purchase_price_eur"
CONF_WARRANTY_CYCLES = "warranty_cycles"
CONF_DOD = "depth_of_discharge"
CONF_MIN_MARGIN_CT = "min_margin_ct"
CONF_FALLBACK_LOAD_W = "fallback_load_w"
CONF_SAFE_MODE = "safe_mode"

DEFAULTS = {
    CONF_PRICE_SOURCE: PRICE_SOURCE_TIBBER,
    CONF_PRICE_ATTR_TODAY: "raw_today",
    CONF_PRICE_ATTR_TOMORROW: "raw_tomorrow",
    CONF_PRICES_ARE: "all_in",
    CONF_TARIFF_MODE: "nl_auto",
    CONF_ENERGY_TAX_CT: 9.161,
    CONF_ENERGY_TAX_2027_CT: 8.80,  # provisional (Fiscale sleuteltabel 2027), final Dec 2026
    CONF_PURCHASE_FEE_CT: 2.05,
    CONF_VAT_PCT: 21.0,
    CONF_EXPORT_VAT: True,
    CONF_EXPORT_FEE_CT: 0.0,
    CONF_POWER_INVERT: False,
    CONF_CAPACITY_KWH: 5.12,
    CONF_MAX_CHARGE_W: 1500.0,
    CONF_MAX_DISCHARGE_W: 1000.0,
    CONF_MIN_SOC: 12.0,
    CONF_MAX_SOC: 100.0,
    CONF_PV_P90_FRACTION: 0.3,
    CONF_ETA_RT: 0.85,
    CONF_ETA_SOURCE: "measured",
    CONF_WEAR_CT: 4.0,
    CONF_DOD: 0.9,
    CONF_MIN_MARGIN_CT: 3.0,
    CONF_FALLBACK_LOAD_W: 500.0,
    CONF_SAFE_MODE: "IDLE",
    CONF_WINDOW_TOL_CT: 1.0,
    CONF_OPERATING_MODE: "shadow",
    CONF_RESPONSE: "balanced",
}

# Keys holding entity ids: redacted in diagnostics (ids can contain an address).
ENTITY_KEYS = {
    CONF_PRICE_ENTITY, CONF_SOC_ENTITY, CONF_POWER_ENTITY, CONF_MAX_CHARGE_ENTITY,
    CONF_MAX_DISCHARGE_ENTITY, CONF_CHARGE_COUNTER, CONF_DISCHARGE_COUNTER, CONF_IMPORT_POWER,
    CONF_EXPORT_POWER, CONF_IMPORT_COUNTERS, CONF_EXPORT_COUNTERS, CONF_SOLAR_TODAY_REMAINING,
    CONF_SOLAR_TOMORROW, CONF_SOLAR_PEAK_TODAY, CONF_SOLAR_PEAK_TOMORROW, CONF_TIBBER_HOME, CONF_BATTERIES,
}

# From this local hour tomorrow's day-ahead prices are fetched every quarter until they are in.
# EPEX publishes ~12:45 CET; Tibber's get_prices had them at 13:15-14:30 (18-21 Dec 2026), while the
# hourly refresh picked them up up to an hour late. Backtest Jan-Oct 2026: known at 13:00 instead of
# 15:00 +EUR 5.6 (2026 rules), ~0 (2027 rules).
PUBLISH_HOUR = 13
PRICE_REFRESH_MINUTES = 60
PRICE_RETRY_MINUTES = 14  # the planner runs every quarter: retry on every tick
PROFILE_REFRESH_HOURS = 6
PROFILE_DAYS = 7
LOAD_PROFILE_DAYS = 14  # load profile window (core.forecast.LIVE_PROFILE); PV history kept as long
VALUE_MAX_AGE_MINUTES = 15  # keep a last valid sensor value through short `unavailable` blips

# Load follower (shadow: computed and published, never written to a device).
SIGNAL_SETPOINT = f"{DOMAIN}_setpoint"
FOLLOW_MIN_INTERVAL_S = 5  # at most one setpoint evaluation per 5 s

OPERATING_MODES = ["shadow", "active"]
RESPONSES = ["aggressive", "balanced", "smooth"]
ETA_SOURCES = ["measured", "manual"]
EFFICIENCY_DAYS = 10  # recorder default purge_keep_days
# Options that the config entities change live (no reload of the integration).
LIVE_KEYS = {"operating_mode", "controller_response", "min_margin_ct", "window_tol_ct", "wear_ct", "eta_rt", "efficiency_source"}
# Entities of other battery controllers; any of them "on" blocks active control (single writer).
FOREIGN_WRITER_PREFIXES = ("switch.omnibattery",)

# Live data (meter, battery power, SOC) missing this long -> persistent notification.
MISSING_NOTIFY_S = 600

# ------------------------------------------------------------------ sizing mode (no battery yet)
CONF_ENTRY_MODE = "entry_mode"           # absent = planner/control entry; "sizing" = sizing only
ENTRY_SIZING = "sizing"
CONF_SIZING_SOURCE = "sizing_source"     # tibber_statistics | meter_statistics
SIZING_SOURCE_TIBBER = "tibber_statistics"
SIZING_SOURCE_METER = "meter_statistics"
CONF_TIBBER_STAT_HOME = "tibber_statistics_home"  # suffix of tibber:energy_consumption_<home>
CONF_PRICE_STAT_ENTITY = "price_statistics_entity"  # all-in import price sensor with statistics
CONF_UNIT_PRICE = "unit_price_eur"
CONF_UNIT_KWH = "unit_capacity_kwh"
CONF_UNIT_CHARGE_W = "unit_charge_w"
CONF_UNIT_DISCHARGE_W = "unit_discharge_w"
CONF_UNIT_CYCLES = "unit_cycles"
CONF_UNIT_DOD = "unit_dod_pct"
CONF_UNIT_YEARS = "unit_calendar_years"
CONF_UNIT_ETA = "unit_eta_rt"
CONF_UNIT_STANDBY_W = "unit_standby_w"
CONF_MAX_UNITS = "max_units"
SIZING_DEFAULTS = {
    CONF_UNIT_PRICE: 1000.0,
    CONF_UNIT_KWH: 5.12,
    CONF_UNIT_CHARGE_W: 1500.0,
    CONF_UNIT_DISCHARGE_W: 1000.0,
    CONF_UNIT_CYCLES: 6000.0,
    CONF_UNIT_DOD: 90.0,
    CONF_UNIT_YEARS: 10.0,
    CONF_UNIT_ETA: 0.87,
    CONF_UNIT_STANDBY_W: 7.0,
    CONF_MAX_UNITS: 3,
}
SIZING_HISTORY_DAYS = 365
SIZING_RERUN_DAYS = 7
