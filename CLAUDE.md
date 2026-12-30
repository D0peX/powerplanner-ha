# CLAUDE.md: powerplanner-ha

A connector-agnostic Home Assistant planner that decides, per price interval, what a home
battery should do, and explains why.

Naming: repository `powerplanner-ha`, HA integration domain `powerplanner`, entity prefix
`powerplanner_`. Code, identifiers, docs and commit messages are in English.

## 0. Role of Claude in this repo

- Default mode: **critical sparring partner**. Challenge assumptions, name failure modes,
  propose test cases before code. The maintainer decides; do not silently implement big design
  changes.
- Never claim a plan is "optimal" without showing the numbers (prices, efficiency, margin).
- If a statement depends on a vendor setting or behaviour you have not verified (e.g. what
  a vendor "manual price" toggle does), say "unverified" and list how to verify.
- No fake precision: forecasts have P50/P90 ranges. Show them.
- No personal data in the repo (addresses, contract numbers, invoices, entity dumps with
  serials). Real exports used as fixtures are anonymised first (section 8b).

## 1. Why this exists (lessons from off-the-shelf battery EMS plugins)

Observed failures that this project must prevent. Each is a regression test (section 8).

1. Charge and discharge in the same quarter (PD controller oscillating around the 12% floor).
2. Charging at expensive moments and discharging at cheap ones.
3. Discharging overnight although the energy is needed in the expensive morning.
4. Planner horizon ends ~15:30 next day, so tomorrow's evening is unplanned; SOC too low.
5. Deficit-driven planning ("what do I lack") instead of price-driven ("what is it worth").
6. Charging early although a cheaper quarter follows.
7. Empty plan on a thin-margin day with **no visible reason** (user cannot tell whether it is
   correct or broken).
8. Opaque knobs with unclear semantics (discharge reserve, peak-shaving reserve, SOC floor
   forcing grid charge at any price, manual price toggles).
9. Fixed 3 price buckets and a 2 ct minimum spread that ignores efficiency.
10. Fixed direction per quarter. A quarter is a **strategy**, not just charge/discharge.

Design principle: **simple surface, transparent internals**. Few user knobs, every variable
visible, every decision has a reason code.

## 1b. Reference scenario (example household, used for defaults and fixtures)

Not a requirement; the code must stay generic. This scenario drives the example numbers and
the first set of connectors.

- Netherlands, dynamic contract (Tibber), smart meter DSMR5 with P1 port, 3-phase connection.
- PV ~4 kWp; the inverter cannot be read, so **no PV actual** (only a forecast). Heat pump
  ~20 kWh/day in winter (24-26 Nov 2026: 48-58 kWh/day grid import incl. battery).
- Battery: Marstek Venus E 3.0, 5.12 kWh nominal (~4.5 kWh usable), single phase, no CT meter,
  hardware SOC floor 12%. Power limits are set by the user in the battery's own connector and
  read from there (example: 1500 W charge, 1000 W discharge; the Nov 2026 history shows
  -1495 / +998 W, consistent).
- Control via Home Assistant over Modbus TCP (RS485-to-Ethernet gateway).
- Home Assistant OS, HA 2026.11 (amd64 VM; PyPI `homeassistant==2026.11.3` requires Python >= 3.14.2). Target the Python version that HA release requires.

## 2. Core economics

Notation: `p_imp`, `p_exp` per kWh, all-in (market + supplier fee + energy tax, VAT as the
tariff profile says). `eta_rt` round trip, `eta_c = eta_d = sqrt(eta_rt)`. `wear` = battery
cost per kWh **discharged** (ct/kWh). The user enters either `wear` directly, or
`purchase_price` + `warranty_cycles`, from which
`wear = purchase_price / (warranty_cycles x usable_kWh)` is computed and shown. Per AC kWh
discharged: `purchase_price / (warranty_cycles x capacity x DoD x eta_d)`. Reference battery:
EUR 1000 / (6000 x 5.12 kWh x 0.9 x 0.911) = **4.0 ct/kWh** (3.6 ct per DC kWh).
Caveat: this is an upper bound. The planner cycles ~150-300 times a year (backtest), so 6000
cycles take 20-40 years and calendar ageing (warranty years, unverified for the Venus E 3.0)
likely ends the battery's life first. The marginal wear of one extra cycle is then lower than
the formula says. Keep the formula as the default and show the sensitivity in the backtest.
Define wear once, per discharged kWh, and use that everywhere.

Break-even for moving 1 kWh (delivered) from quarter `t_c` to quarter `t_d`:

```
margin = p_discharge(t_d) - p_charge(t_c) / eta_rt - wear - standby_cost_per_kwh
act only if margin > min_margin + risk_buffer(forecast uncertainty)
```

`p_charge` is `p_imp` for grid charging and `p_exp` (opportunity cost) for PV charging.
`p_discharge` is the **avoided** `p_imp` when discharging to own load, `p_exp` when exporting.

Worked example (reference scenario, 28 Nov 2026): charge 0.33, discharge 0.41, eta_rt 0.83
-> 0.33/0.83 = 0.398 -> margin 1.2 ct/kWh before wear. With measured 0.858: 2.5 ct.
Only the 17:00 peak quarters reach 0.41, and only household load in those quarters can be
covered (no export after saldering), so the deliverable energy at that price is roughly
`min(load, max_discharge_W) x 0.25 h` per peak quarter, well below the 4.5 kWh usable.
Gross gain is therefore at most a few ct per day, before wear.
**Correct decision: IDLE, reason "margin 1.2 ct < min_margin".** The planner must output
that sentence, not an empty plan.

Rules:
- Use **measured** efficiency (rolling, from lifetime counters) with a user override, and
  show both. Efficiency depends on power level: lower power is usually more efficient.
- Import and export prices are **separate series** and the planner must never assume
  `p_exp = p_imp`. See section 2b for the Dutch rules after saldering ends.
- Charging from PV is not free: its opportunity cost is `p_exp`. Until end 2026 (saldering)
  `p_exp ~ p_imp`, so storing PV is worth roughly nothing minus losses; the battery earns
  mainly from arbitrage. From 2027 this flips (section 2b).
- Value of energy left in the battery at horizon end (terminal value) is conservative:
  low percentile of expected future discharge value x eta_d. Never zero (causes dumping) and
  never the max (causes hoarding).
- **Two numbers per stored kWh, never mixed up** (proposal, maintainer decides):
  - `stored_cost` (backward): weighted average cost of the energy currently in the battery,
    per **deliverable** kWh: `sum(paid) / (kWh_in x eta_rt)`, PV charged at `p_exp`.
    Example: 2 kWh at 20 ct = 40 ct -> 1.66 kWh deliverable -> 24.1 ct/kWh, +5.6 wear =
    29.7 ct. Used for explanation and the savings report. **Not a decision rule**: it is a
    sunk cost. A rule "discharge when price > stored_cost" discharges at the first 31 ct
    quarter although 41 ct follows (failure 3), and never discharges energy that was bought
    too dear, so the battery stays full and blocks cheap or PV charging.
  - `stored_value` (forward): what one more kWh in the battery is worth from now on, given the
    known prices ahead, the forecast load/PV, the power caps and the option to recharge cheaper
    later (the DP's marginal value dV/dSOC, the "water value"). Decision rule: discharge in
    quarter t if `p_discharge(t) - wear >= stored_value(t+1)`; charge if
    `p_charge(t) / eta_rt < stored_value(t+1)` (both by more than min_margin).
  Both are published as sensors so the user sees "what it cost" and "what it is worth".
- `min_margin` is a user knob with a documented default (proposal: 3 ct/kWh, to be tuned by
  backtest), not a hidden constant.

## 2b. Netherlands after saldering (from 1 Jan 2027)

Source: Tibber example invoice "Voorbeeldfactuur 2027" (May 2026 numbers, illustration of the
announced change; verify against a real 2027 invoice and the official tax rates).

- Until 31 Dec 2026: exported kWh are netted against imported kWh **on the annual bill**, so
  one exported kWh is worth the full import price, up to the yearly import total. Netting is
  annual, not per quarter; excess export beyond annual import only earns a feed-in fee.
- From 1 Jan 2027 the invoice lines **purchase fee, sales fee and energy tax are removed from
  the feed-in section.** What remains is the market price per kWh. Example: 145.81 kWh x
  3.29 ct = EUR 4.79 instead of EUR 18.14 (old, 12.44 ct/kWh).
- The import side keeps its components: in the example 8.18 ct market + 2.05 ct purchase fee +
  9.16 ct energy tax = 19.39 ct excl. VAT (~23.5 ct incl. 21% VAT). Export 3.29 ct. Gap
  ~16 ct excl. VAT in that example.
- VAT is calculated on the net invoice subtotal (the example shows VAT rising from 3.86 to 6.67
  because less is credited). Treat VAT on export as a configurable flag and do not guess; test
  against a real 2027 invoice.
- Feed-in costs ("terugleverkosten"): **none at Tibber from 2027** (Tibber support article
  "Salderen vanaf 2027", read 29 Nov 2026: no feed-in costs; the current verkoopvergoeding of
  EUR 0.0248/kWh incl. VAT = 2.05 ct excl. VAT disappears; export earns the actual quarter market
  price without EB or fee). Other suppliers may charge them: optional per-kWh export fee.
- Verified on the example invoice (May 2026 rates, 6 pages, image PDF): import 226.48 kWh at
  8.18 market + 2.05 inkoopvergoeding + 9.16 EB (excl. VAT); export 145.81 kWh at -3.29 ct;
  VAT 21 % on the net subtotal 43.91 - 4.79 - 7.36 = 31.76 -> 6.67. So the export credit lowers
  the VAT base (export_vat=True) as long as the monthly subtotal stays positive.
- Energy tax per year in the tariff profile: 2026 9.161 ct excl. VAT; 2027 **8.80 ct**
  (Fiscale sleuteltabel 2027, 15 Sep 2026; confirmed by Tibber's customer mail of 30 Nov 2026:
  first band 0-10,000 kWh EUR 0.1108 -> 0.1065 incl. 21 % VAT = 9.157 -> 8.802 ct excl. VAT).
  Higher bands (10,001-50,000 kWh: EUR 0.0807 -> 0.0821 incl. VAT) are not modelled: the planner
  uses one marginal rate, correct for households below 10,000 kWh a year. User knob
  `energy_tax_2027_ct`. The fixed "vermindering energiebelasting" (EUR 628.69/yr in 2027) and
  grid-operator fees are per connection, not per kWh, so they do not affect decisions.
- Same mail: export from 2027 earns "the market price of that quarter, without energy tax and
  VAT"; no feed-in costs, the sales fee disappears; 2026 export is still settled under netting
  (corrections possible after 1 Jan). Whether "without VAT" means the credit is excl. VAT
  (export_vat=False) or only describes the per-kWh price while VAT is still computed on the net
  subtotal as in the example invoice (export_vat=True, current default): **unverified**; check
  the first 2027 invoice. Effect is small (export ~3.3 vs ~4.0 ct; backtest gain EUR 199 vs 224).
- **The market price can be negative:** exporting then costs money. Negative export price
  must be modelled (ABSORB_PV or curtail rather than export).
- **Metering:** a Dutch 3-phase smart meter sums the phases instantaneously, so a single-phase
  battery needs no phase balancing; plan on the net P1 total. Import and export registers are
  separate and are **not** netted over time within a quarter: importing in minute 1 and
  exporting in minute 5 both count. After saldering this makes fast P1 tracking
  (SELF_CONSUME) worth real money. Phase summing verified on the reference meter (30 Nov 2026):
  L1 exporting 30-120 W while L3 imported ~560 W for 8 minutes moved the export register by 0 Wh.
  The DSMR per-phase `power_production` sensor shows such phase export; the follower must use the
  netted total (P1 import - export), never the per-phase production.
- Consequences for the planner:
  1. Value of a stored PV kWh used later = avoided import price (~23 ct) vs ~3 ct exported.
     ABSORB_PV and SELF_CONSUME dominate; grid-to-grid arbitrage becomes secondary. This is
     the maintainer's main goal for the battery; load shifting is a bonus. With a ~15 ct
     margin per stored PV kWh, wear (4 ct) does not block daily PV cycling.
  2. **Never discharge into the grid** unless the export price beats the best alternative use.
     DISCHARGE(P) is capped at household load by default.
  3. Opportunity cost of PV charging is the (low) export price, so PV charging margin is large.
  4. The tariff is a **profile with a switch date**: `import = market + fee + EB (+VAT)`,
     `export = market (+ optional fee/VAT)`, each component with a valid-from date. Model the
     2026-2027 switch so backtests on 2026 data and forward plans in 2027 both work.
  5. Energy tax also sits on grid charging, so grid-to-battery arbitrage uses the **full
     import price** at charge time and the full import price avoided at discharge time.
     EB is per-year configurable (9.16 ct excl. VAT is the 2026 rate in the example).
  6. Year-end corrections of tax on feed-in: ignore in planning, expose in the savings report.

## 3. Modes (per quarter strategy)

```
IDLE            battery neither charges nor discharges (grid only)
SELF_CONSUME    track P1 to ~0 within limits: discharge to cover load, charge from PV surplus
ABSORB_PV       charge from PV surplus only, never discharge
CHARGE_GRID(P)  forced grid charge at power P
DISCHARGE(P)    forced discharge at power P (to load; to grid only if allowed)
```

- Decided: SELF_CONSUME and NET_ZERO are one mode (SELF_CONSUME). Implementation is the
  device's own mode if it can see the grid (CT meter), otherwise the brain's P1 loop
  (reference scenario). The adapter hides which one.
- Direction lock is **per mode**: CHARGE_GRID never discharges, DISCHARGE and IDLE never charge,
  ABSORB_PV never discharges. SELF_CONSUME may change direction because it is deliberately a
  controller.
- "Strategies" such as *load shift* or *solar first* are **not** extra modes or user switches
  (that would reintroduce failure 8). They are what the price-driven optimiser produces, and
  they surface as a derived `strategy` label per quarter next to the reason code, e.g.
  `ABSORB_PV_BEFORE_DEARER` -> "solar first", `CHARGE_CHEAPEST_WINDOW` + `DISCHARGE_PEAK` ->
  "load shift". Proposal; maintainer decides the label set.
- Internally the planner optimises **energy flows per quarter** (grid->battery, PV->battery,
  battery->load, battery->grid); the mode is derived from the chosen flows. This keeps the DP
  simple and makes the mode set extensible.
- Minimum dwell time per mode (relay wear, command latency) and hysteresis around SOC limits
  (hardware floor 12%): approach the floor, stop, stay stopped until the plan says otherwise.
- Plan stability: do not replace the active plan unless the improvement exceeds
  `replan_threshold` (ct) to avoid flip-flopping when prices/forecasts jitter.

## 4. Inputs ("signals") and what to do with them

Each signal has: source connector, unit, update interval, staleness limit, fallback.

| Signal | Notes |
|---|---|
| Dynamic prices (import/export) | EPEX day-ahead, 15-min since Oct 2025; billed per quarter. The supplier adds fees/tax via the tariff profile. Verified on the Nov 2026 history: the HA Tibber price entity's *state* is hourly and equals the mean of the 4 quarter prices (max diff 0.01 ct); a quarter-resolution price entity is available from the supplier's integration (entity chosen in the config flow). Within-hour spread was 1.8 ct on average, max 8.2 ct. **The official HA Tibber price sensor has no future prices** (checked 28 Nov 2026: attributes are only avg/min/max, peak/off-peak, intraday ranking, plus account data). The planner needs today + tomorrow as a series, so the PriceProvider reads an action response: **`tibber.get_prices` verified 28 Nov 2026**, returns `{prices: {<home nickname or "null">: [{start_time, price}]}}`, 15-min, all-in import incl. VAT, today 00:00-24:00 without parameters (whether `end` past tomorrow 24:00 is accepted and whether tomorrow appears after 15:00: unverified); parser in `core/prices.py` or a market-price source (e.g. Nord Pool) plus the tariff profile, or any sensor that carries a forecast list in its attributes (adapter per format). Still accept 60-min input and resample internally to 15 min. **Publication: tomorrow's prices (until 24:00 local): EPEX ~12:45 CET, in Tibber's get_prices at 13:15-14:30 (18-21 Dec 2026); fetched every quarter from 13:00**; before that the horizon ends at 24:00 today and is partial -> terminal value + typical next-day shape, never assume "tomorrow is free". |
| Efficiency | Measured rolling + override; per power band if data allows. |
| Solar forecast | Excess = PV - load, not raw PV. Show P50/P90. Sources: Forecast.Solar/Solcast/own regression. Reference scenario: only **totals** from a forecast integration (`energy_production_today_remaining`, updated hourly, plus a tomorrow total), which the maintainer treats as a rule of thumb. Successive hourly values of *remaining today* give an hourly shape for backtests/calibration (mixed with forecast revisions). Forecast.Solar also feeds hourly Wh to the Energy dashboard (solar forecast platform); reading that from another integration is unverified. v1: spread the daily total over a sun-elevation shape for the HA location (`hass.config`, never stored in the repo); wide band (P90 well below P50); later calibrate against observed P1 export. |
| Own load | **Gross load = P1_net + PV + P_batt**, with `P1_net` positive = import, `P_batt` positive = discharge (negative = charge). Never learn from P1 alone (battery distorts it). **PV actual is optional:** without it (reference scenario) learn and plan on **net load = P1_net + P_batt** (load minus PV). Per quarter the planner only needs net load, so backtests stay exact; only forecasting suffers (load and PV are entangled), so subtract the PV forecast as an estimate and show that it is one. Profile per weekday/time, 7-day rolling, temperature/degree-day regression (heat pump). |
| Load shifting first | Controllable loads (heat pump, boiler, EV) are cheaper to shift than cycling the battery (no 14-17% loss, no wear). Expose them as optional "flex loads" with the same price signal. |
| Battery state | SOC, hardware min/max, usable kWh, max charge/discharge power, temperature/derate. |
| Power limits | Max charge/discharge W are read from the battery connector (the user sets them there), never duplicated as powerplanner knobs. Shared-group/fuse limits are out of scope for v1. |
| Standby/idle losses | Measure inverter self-consumption; include in margin. |
| Wear cost | User parameter, visible in every margin calc. |
| Price spread/regime | Negative prices ahead -> keep capacity free; large spreads -> go aggressive. |
| Uncertainty | Forecast error bands drive a risk buffer on min_margin. |
| Manual override | User force mode always wins, with timeout back to auto. |
| Time | Local tz (Europe/Amsterdam), DST days with 92/100 quarters. All internal timestamps UTC-aware. |

## 5. Planner

- Rolling horizon, re-plan every quarter and on new price publication.
- Objective: minimise `sum(p_imp*g_imp - p_exp*g_exp + wear*discharged_kWh) - V_terminal(SOC_end)`.
- State: SOC discretised (e.g. 0.05 kWh); actions: energy-flow choices with a few power levels.
  A **pure Python DP** over ~96-192 quarters x ~100 SOC states x ~10 actions is tiny and needs
  no solver dependency. Keep an interface so an LP (EMHASS-style) can replace it.
- Uncertainty: v1 plans on P50 load/PV and applies the risk buffer on margins; P90 is used for
  safety checks (e.g. morning coverage). Stochastic DP only if backtests show it pays.
- Planner output per quarter: `mode`, `power`, `expected_soc`, `expected_cost`, `reason_code`,
  `margin_ct`, `alternatives_considered` (top 2).
- Reason codes (stable strings): `IDLE_MARGIN_TOO_LOW`, `CHARGE_CHEAPEST_WINDOW`,
  `DISCHARGE_PEAK`, `HOLD_FOR_LATER_PEAK`, `ABSORB_PV_BEFORE_DEARER`, `SELF_CONSUME_DEFAULT`,
  `EXPORT_BETTER_THAN_STORE`, `FREE_CAPACITY_FOR_NEG_PRICE`, `AT_SOC_FLOOR`, `AT_SOC_CEILING`,
  `LIMIT_POWER_CAP`, `PARTIAL_HORIZON`, `DATA_STALE_SAFE_MODE`, `MANUAL_OVERRIDE`.
- Two operating modes per install, both first-class: **shadow** (default for every new install:
  read-only, plans and explains, logs what the battery actually did and the hypothetical cost
  difference; safe next to any other EMS, so anyone can try it) and **active control** (explicit
  opt-in, only with a verified battery adapter and no other writer).

## 6. Architecture

HACS ships only `custom_components/<domain>/`, so the pure core lives inside it but must
never import `homeassistant` (enforced by a test or import-linter).

```
custom_components/powerplanner/
  core/        pure Python: models, DP planner, forecasts, economics, tariff profiles,
               reason codes. Unit-testable, backtestable from CSV.
  connectors/  adapters implementing the interfaces below (may use HA state).
  __init__.py, config_flow.py, coordinator.py, sensor.py, select.py, services.yaml,
  diagnostics.py, manifest.json   thin HA layer, no business logic.
tools/         backtest CLI: replay history CSV through the core (not shipped by HACS).
tests/         core tests (no HA), HA tests via pytest-homeassistant-custom-component.
fixtures/      anonymised CSV exports (section 8b).
```

Connector interfaces (capabilities declared, planner adapts):

```
PriceProvider     get_prices(start, end) -> import[], export[]  (15 or 60 min, resampled)
SolarForecast     get_forecast() -> P50[], P90[]
LoadMeter         gross_load_history(), current_p1(), pv_power(), battery_power()
BatteryAdapter    capabilities() -> {min_soc, max_soc, max_charge_w, max_discharge_w,
                                     supports: [IDLE, SELF_CONSUME, CHARGE_GRID,
                                                DISCHARGE, ABSORB_PV]}
                  read_state() -> soc, power, temp
                  apply(mode, power) -> ack
FlexLoad          optional (heat pump, EV, boiler)
```

First connectors (no third-party EMS involved, the brain is the only controller):

- Prices: Tibber price entity (HA sensor with price attributes).
- Meter: DSMR P1 entities.
- Battery: **Marstek Venus via the Modbus TCP integration
  `fonske/MarstekVenusV3-modbus-TCP-IP`** (HA entities over Modbus TCP). The adapter talks to
  HA entities; it does not implement Modbus itself in v1. Entity names are configured in the
  config flow, not hard-coded; the names below are examples (prefix `marstek_m1`, verify):
  `select.marstek_m1_user_work_mode`, `select.marstek_m1_rs485_control_mode`,
  `select.marstek_m1_forcible_charge_discharge`, numbers for forcible charge/discharge
  power, max charge/discharge power and `number.marstek_m1_charge_to_soc`, sensors for SOC,
  AC power, lifetime/daily charging and discharging energy, round-trip efficiency.
  **Read 28 Nov 2026:** it is not a custom integration but a YAML package for HA's built-in
  `modbus` integration (hub `marstekvenus1`, port 502, EMS firmware >= V144). Register map:
  42000 RS485 control (0x55AA enable / 0x55BB disable; 42000-42999 only work when enabled),
  42010 forcible 0 stop / 1 charge / 2 discharge, 42011 charge-to-SOC (overrides 42010),
  42020/42021 forcible charge/discharge W, 43000 user work mode (0 manual = schedule registers
  43100-43129, 1 anti-feed, 2 AI), 44002 max charge W, 32202 AC power (int32), lifetime
  counters. Selects/numbers are **template entities with `optimistic: true`** that call
  `modbus.write_register`: their state shows what was written, not what the device accepted.
  The adapter must read back via the register sensors (`sensor.marstek_m1_*_number`).
  Scan intervals 10-30 s for control and power registers (read-back latency up to 30 s).
  The maintainer chose this package as the battery connector (generic HA entities, so other
  batteries only need their own entity mapping). Watchdog/expiry of a forcible command is not
  documented: still unverified. Alternative to evaluate later: the
  device's local network API (unverified for this model/firmware).
- **Observed on the reference install (28 Nov 2026, read-only API):** the `marstek_m1_*`
  entities exist but are all `unavailable`; the battery is live under a second integration
  with prefix `marstek_venus_*` (which integration: unverified, ask the maintainer):
  control `switch.marstek_venus_rs485_control_mode`, `select.marstek_venus_force_mode`
  (e.g. `Discharge`), `number.marstek_venus_set_charge_power` / `set_discharge_power`,
  limits `number.marstek_venus_max_charge_power` / `max_discharge_power` (1500/1000 W),
  cutoffs `number.marstek_venus_charging_cutoff_capacity` / `discharging_cutoff_capacity`
  (100/12 %), switches `battery_allow_charge` / `allow_discharge` / `manual_mode`;
  state `sensor.marstek_venus_battery_soc`, `ac_power` (+ = discharge, confirmed: 905 W while
  `inverter_state` = Discharge), `battery_power` (DC, **opposite sign**: -1055 W at the same
  moment), `stored_energy`, lifetime counters `total_charging_energy` /
  `total_discharging_energy`, `round_trip_efficiency_total`. These belong to the old EMS
  (OmniBattery, own Modbus client, `switch.omnibattery_*`), which is still active. The
  `marstek_m1_*` package is disabled; it is the intended connector. Never run both Modbus
  clients against the device at once (two writers; concurrent TCP connections unverified).
- **Switch-over done 28 Nov 2026 ~18:40 local:** OmniBattery disabled, `marstek_m1_*` package
  active. Read-back: RS485 control register 21947 (disable), user work mode 0 (manual),
  forcible 0 (stop), `inverter_state` Standby, AC power 0 W (DC -8 W), SOC 41.5 % = 2.12 kWh
  remaining, lifetime counters 194.01 / 164.96 kWh (continuous with the old entities).
  Device power limits (register 44002 etc.) read **2500 / 2500 W**; the 1500/1000 W seen before
  were the old EMS's own settings. The planner reads whatever the connector reports.
  Open: contents of the manual-mode schedule (43100-43129) while RS485 control is disabled.
- Efficiency sensor: `round_trip_efficiency_total` (85.04 %) equals lifetime discharged /
  charged (164.86 / 193.86 kWh) **without SOC correction**; depending on the SOC at
  commissioning the true value lies between ~0.84 and ~0.86. Whether the counters are AC or
  DC side is unverified (AC 905 W vs DC 1055 W in one snapshot would mean ~14 % one-way
  discharge loss at 1 kW, which does not fit 85 % round trip if counters are AC). The
  AC-based Nov 2026 backtest gave 0.838. Measured efficiency must correct for the SOC change.
- Mapping of modes to the Marstek (hypothesis, verify):
  `IDLE` = RS485 control on, forcible = stop, power 0; `CHARGE_GRID(P)` = forcible charge
  with power P and `charge_to_soc` target; `DISCHARGE(P)` = forcible discharge with P;
  `SELF_CONSUME` = battery's own work mode if it has a grid CT meter, otherwise
  a P1-tracking loop in the brain with explicit deadband, ramp limit and P1 update rate
  (DSMR5 telegrams every 1 s; the loop must tolerate latency of the Modbus write path).

Items to verify in the Marstek adapter before enabling control:

| Question | Why it matters |
|---|---|
| Does RS485 control mode need to be enabled, and does it disable the device's own work mode? | Single-writer rule |
| Does a forcible command expire (watchdog/timeout) or persist? | Re-send cadence, safe default on HA restart |
| Minimum write interval / flash wear on registers | Rate limiting |
| Min SOC (hardware 12%) and max charge/discharge W enforced by device or by us? | Clamp logic |
| Response latency of a mode change and of a power change | Dwell time, quarter-boundary timing, P1 loop tuning |
| Which entity reports real AC power signed (charge/discharge)? | Gross-load reconstruction. Nov 2026 history: `sensor.marstek_venus_ac_power`, positive = discharge (a -1492 W step raised P1 by ~1460 W). Confirm on the Modbus integration. |
| Do lifetime counters reset or have gaps? | Measured efficiency |

Why a custom integration with a pure-Python core (decision record):

| Option | Verdict |
|---|---|
| YAML/blueprints | Cannot optimise. Rejected. |
| Node-RED | Hard to test/version, bucket logic leaks in. Rejected. |
| AppDaemon / pyscript | Fast prototype, poor distribution, no config flow. Prototype only. |
| Add-on (Docker, EMHASS style) | Free choice of libs, but supervised-only and heavy. Possible later for LP solver. |
| **Custom integration (HACS) + pure-Python core** | Best fit: config flow, entities, tests, one install for everyone. **Chosen.** |
| Reuse EMHASS/HAEO as solver | Good for LP; its Modbus dispatch is DIY. Keep as optional backend behind planner interface. |

Entities published (all with `unique_id`): plan sensor (attributes: full quarter array; keep
under the HA recorder attribute size limit or exclude from recorder), current
mode/power/reason, margin now, effective efficiency, terminal value, `stored_cost` and
`stored_value` (ct/kWh, section 2), forecast sensors,
`savings_today` and `savings_total` vs "no battery" baseline.

## 7. Safety and robustness

- Stale or missing data -> `DATA_STALE_SAFE_MODE` = SELF_CONSUME or IDLE (configurable);
  never forced charging on guesses.
- Respect adapter limits before every command; clamp, don't fail.
- Short sensor dropouts (the Nov 2026 history has 3 `unavailable` price states in 4 days)
  must not trigger safe mode: keep the last valid series until its staleness limit expires.
- Rate-limit commands; verify the battery acknowledged (read-back) and re-send on mismatch.
- Single writer: if another EMS controls the battery, refuse to enable active control.
- On HA restart or integration unload: put the battery in the configured safe mode, never
  leave a forcible charge/discharge running unattended.
- Country/tariff logic lives in a tariff profile file, not scattered in code.

## 8. Test cases (write these first)

1. **Thin margin**: charge 0.33, discharge 0.41 for 1-2 quarters, eta 0.83 -> IDLE with
   `IDLE_MARGIN_TOO_LOW`.
2. **Big spread** (fixture days with ~16 ct net spread): charge at the cheapest quarters,
   discharge at the dearest, SOC reaches the floor only after the last dear quarter.
3. **No same-quarter charge+discharge** in any mode except SELF_CONSUME.
4. **Floor bounce**: SOC at 12% with load -> stays stopped, no 1-minute charge/discharge cycles.
5. **Cheaper quarter follows**: do not charge now if charging 1-3 quarters later is cheaper.
6. **Solar vs later peak**: with PV surplus now and a dearer quarter later, ABSORB_PV; if export
   price is higher than later charge-discharge value, export instead.
7. **Negative price ahead**: keep capacity free; allow discharge before it if margin positive.
8. **Partial horizon** (tomorrow unknown, 12:00): no discharge that leaves the next morning
   uncovered; terminal value applied; reason `PARTIAL_HORIZON`.
9. **Night/morning**: no night discharge when morning price is higher and no cheaper charge
   comes first.
10. **Power caps**: discharge 1000 W cap covers only part of load; planner values only the
    energy actually deliverable.
11. **Connector limits**: planner uses max charge/discharge W as read from the connector
    (1500/1000 W example); changing them in the connector changes the plan, no restart.
12. **Stale prices** -> safe mode, no crash. A single `unavailable` blip shorter than the
    staleness limit does **not** enter safe mode.
13. **DST** days with 92/100 quarters (last Sunday of March/October).
14. **1 Jan 2027** export-price switch changes decisions on PV days.
15. **Efficiency drift**: measured 0.858 vs set 0.83 changes a marginal decision; both shown.
16. **Heat-pump cycling noise**: load forecast uses gross load, not battery-distorted P1.
17. **Plan stability**: +-1 ct price jitter does not flip the plan.
18. **Post-saldering PV day** (export 3.3 ct, import ~23 ct): surplus PV goes to the battery,
    not the grid; no grid export from discharge.
19. **Negative market price** with PV: export is a cost; planner chooses ABSORB_PV/curtail.
20. **Tariff switch** on 2027-01-01 inside one horizon: import/export series change mid-plan.
21. **Gross-load sign convention**: charging, discharging and PV export each reconstruct the
    same household load.
22. **Hourly price input**: 60-min prices resampled to 15 min give the same plan as
    equivalent 15-min input.
23. **Restart safety**: HA restart during CHARGE_GRID ends in safe mode, not a stuck charge.
24. **Backtest**: replay recorded history; report savings vs no-battery and vs the recorded
    actual battery behaviour (old EMS period, data only).
25. **Sunk cost**: battery full of energy bought at 40 ct, remaining prices 30-38 ct ->
    discharge in the dearest remaining quarters anyway; `stored_cost` is shown, not obeyed.
26. **Early-above-cost trap**: stored_cost 29.7 ct, 06:00 at 31 ct, 08:00 at 41 ct with enough
    load -> hold at 06:00 (`HOLD_FOR_LATER_PEAK`), discharge at 08:00.

## 8b. Fixture data (CSV exports)

Anonymised exports from a real installation drive tests 2, 21 and 24. Expected format, one
file per signal or one wide file, timestamps ISO 8601 with offset:

| Column | Unit | Sign convention |
|---|---|---|
| `ts` | ISO 8601, start of interval | |
| `p_imp_eur_kwh`, `p_exp_eur_kwh` (optional) | EUR/kWh incl. VAT | |
| `grid_import_kwh`, `grid_export_kwh` | kWh per interval (from meter counters) | both >= 0 |
| `pv_kwh` | kWh per interval | >= 0 |
| `batt_charge_kwh`, `batt_discharge_kwh` | kWh per interval (AC side) | both >= 0 |
| `soc_pct` | % at interval start | |
| `outdoor_temp_c` (optional) | deg C | |

Interval 15 min preferred; HA statistics (5 min / hourly) are acceptable and resampled.
Remove serials, location and account identifiers before committing.

Second accepted input: the raw HA history export (`entity_id,state,last_changed`, UTC, one
row per state change). The import tool integrates power step-wise (a state holds until the
next change) into 15-min kWh, splits sign into import/export or charge/discharge, drops
`unavailable`/`unknown`, and writes the wide format above. Raw exports never go in git
(`fixtures/raw/` is gitignored); only the aggregated, anonymised quarter files are committed.

HA retention (explains "lower resolution before ~10 days ago"): the recorder keeps raw states
and 5-min statistics for `purge_keep_days` (default 10); older data exists only as hourly
long-term statistics (mean/min/max for power, sum for energy counters). Consequences: export
raw history at least every 10 days (or raise `purge_keep_days`), and for long backtests use
the **energy counters** (`total_increasing`), whose hourly sums stay exact, rather than
power sensors.

Minimum entity set for a usable backtest: grid import/export **energy counters** (all
tariffs; they keep import and export apart within a quarter, P1 power hourly means do not),
battery AC power, SOC, price. PV actual is optional (see section 4, own load).

Hourly statistics semantics in the HA export (verified on a Nov 2026 export by matching
counter differences with the P1 hourly mean): rows are labelled with the hour start; power,
price and SOC rows are the **mean over that hour**, counter rows are the **state at the end of
that hour**. `tools/ha_history.py` detects where statistics end and raw states begin, and marks
each quarter `source = hourly_stats | raw`.

## 9. Variables inventory (keep this table in docs, extend when adding)

Prices (import/export/taxes/fees), eta_rt (set + measured), wear, standby loss, min_margin,
risk_buffer, replan_threshold, terminal value percentile, SOC min/max/hardware floor,
max charge/discharge W (from connector), standby_w (measured), PV forecast P50/P90, gross-load
forecast P50/P90, temperature/degree days, flex-load availability, dwell time, command
latency, P1 loop deadband/ramp, override timeout, timezone/DST, tariff profile, price
resolution.

## 10. Roadmap

1. `core/` + backtest CLI on the CSV fixtures (prove value offline, both 2026 and 2027 tariff).
2. Dashboard-ready plan output and reason codes; **shadow mode** for 2-4 weeks (battery runs
   in its own mode, brain only plans and logs).
3. Marstek Modbus connector, active control behind explicit opt-in.
4. Flex loads (heat pump), solar/load forecast improvements.
5. Publish to GitHub/HACS with docs, backtest report, and the test catalogue above.

### MVP status (step 1, Nov 2026)

Done: `core/` (models, reasons, economics incl. `StoredCostTracker`, resampling, gross load, `prices.py` (tibber.get_prices + generic list parser, cut at first gap), `solar.py` (sun-elevation spread of a forecast total, P90 fraction),
DP planner with `stored_value`), `tools/ha_history.py` (raw HA export -> quarters),
`tools/backtest.py` (no battery vs recorded vs powerplanner, rolling, day-ahead publication
at 15:00). Tests: `.venv/bin/python -m pytest` (core runs on Python >= 3.9; HA tests later need
the Python version HA requires).

Backtest 9-27 Nov 2026 (17.6 days, 792 of 1687 quarters from hourly statistics, prices from
quarter data after 18 Nov, publication 15:00, start at recorded SOC, oracle net load):

| wear / min_margin | recorded old EMS | powerplanner | powerplanner cycles |
|---|---|---|---|
| 5.6 ct / 3 ct | -EUR 6.24 | +EUR 2.58 | 6.3 |
| **4.0 ct / 3 ct (reference wear)** | **-EUR 4.54** | **+EUR 3.23** | 7.1 |
| 4.0 ct / 2 ct | -EUR 4.54 | +EUR 3.32 | 7.7 |
| 3.0 ct / 2 ct | -EUR 3.56 | +EUR 3.75 | 8.7 |
| 0 / 1 ct | -EUR 0.48 | +EUR 5.51 | 13.8 |

(SOC-adjusted, vs no battery EUR 262.64.) Old EMS: 25 cycles, avg charge 38.1 ct vs discharge
44.9 ct (ratio 1.18 < 1/0.83 = 1.20 needed to break even), 127 quarters with charge+discharge.
Implied round-trip efficiency from energy and SOC: 0.838 (set value 0.83).
Hourly vs quarter prices changed a 4-day result by at most EUR 0.04. Publication time matters
more: on 18 Nov a 27 ct window before the next morning's 44 ct peak is only usable if tomorrow
is known by 13:00; at 15:00 it has passed (failure 4 in miniature). A typical next-day price
shape in the terminal value would catch it.

Backtest Jan-Oct 2026 (303 days of hourly statistics, before the battery existed: grid
counters + all-in price only, simulated battery, start SOC 50 %, replan hourly, wear 4.0 ct,
min_margin 3 ct, oracle net load). `nl2027` = same market prices, recovered from the all-in
price with the NL_2026 components, with 2027 rules (no netting, export = market x 1.21):

| Scenario | no battery (registers) | with powerplanner incl. wear | gain | cycles |
|---|---|---|---|---|
| 2026 saldering | EUR 1038 | EUR 954 | EUR 84 (arbitrage only) | 158 |
| 2027 no netting | EUR 1271 | EUR 1046 | EUR 191-224 | 213 |
| 2027, wear 1 ct / margin 2 ct | EUR 1271 | EUR 1016 | EUR 222-255 | 238 |

- Ending saldering costs this household ~EUR 232 over these 10 months without a battery; with
  the battery the 2027 cost (EUR 1046) is almost back at the 2026 level (EUR 1038).
- 2027: 840 kWh PV stored (80 % of all charging), export drops from 1471 to 630 kWh (hourly-
  netted). Remaining export is mostly battery full (`AT_SOC_CEILING`).
- Gain range: low end vs quarter-netted baseline, high end vs real registers (hourly data
  spreads import and export evenly, so within-hour self-consumption is invisible).
- 2500 W instead of 1500 W charge: +EUR 6; 2500/2500 W: +EUR 11 (efficiency at higher power not
  modelled). Export without VAT credit: gain EUR 199.
- Payback at ~EUR 230/year (2027): ~4-5 years on EUR 1000. Cycling ~250/year: calendar-limited
  rather than cycle-limited (section 2, wear).
- Caveats: 2026 prices as proxy for 2027, EB 2026 used (the 2027 rate is published, Tibber
  support article "Salderen vanaf 2027"; not yet entered: the page refuses automated fetches), perfect load/PV foresight, 5-day
  price gap in Feb skipped.

HA layer v0.1 (28 Nov 2026), **shadow only**: config flow (prices -> battery -> grid -> solar ->
economics, options flow for solar/economics), coordinator (quarter tick +5 s; Tibber
`get_prices` per start date, today and tomorrow; recorder hourly statistics -> 7-day median
net-load profile; PV totals spread by sun elevation with peak-time shift; last valid value held
15 min through `unavailable`; safe mode with reason instead of exceptions), 14 sensors incl.
plan (quarters not recorded), stored_value/stored_cost, shadow log (Store, 7 days) and
diagnostics (entity ids redacted). HA tests (`tests/ha`, 7) run with
`.venv-ha/bin/python -m pytest` on Python 3.13 against the HA 2026.2 test harness
(pytest-homeassistant-custom-component 0.13.316); the exact 2026.11 harness needs Python 3.14.
Live read-only dry run on the reference install (28 Nov 18:56): holds at 35.9 ct
(`HOLD_FOR_LATER_PEAK`, stored value 36.4 ct), discharges in 6 quarters of the 29 Nov 17:45-20:15
peak (43.5 ct), expected EUR 0.55 incl. wear. Load profile 1.5-2.7 kWh/h (heat pump).

v0.2 (28 Nov 2026): config flow v2 detects connectors (`connectors/presets.py`, pure):
Tibber action, Marstek fonske units m1..mN (several units = one virtual battery, capacity and
limits summed), DSMR meter (English entity names), Forecast.Solar. Manual steps only where
chosen. Tariff regime `nl_auto` / `nl_no_netting` (2027 rules now) / `equal` / `zero`, with
supplier fee, energy tax, VAT, export VAT and feed-in cost as knobs (`core.tariff.nl_profile`).
Sensors get fixed ids `sensor.powerplanner_*` (HA otherwise prefixes the area name).
Bug found live: v1 let the user mark Tibber prices as "market", which added fee, tax and VAT a
second time (57 ct instead of 36 ct). Tibber is now always all-in; migration v1 -> v2 fixes the
entry and resets the stored-cost tracker. Regression test in `tests/ha`.

v0.2.1 (29 Nov 2026): plan sensor gets `price_ct`, `export_ct`, `net_load_kwh`, `value_ct` per
quarter and a `segments` attribute (`core/summary.py`: runs of equal mode+reason merged);
`docs/dashboard.md` has an apexcharts-card chart (price vs stored value, power, SOC) and a
Markdown table. Live 29 Nov: discharge planned in scattered single quarters 16:45-19:15
(922/553 W), `margin_ct` negative on discharge quarters (it is the best round trip through
the quarter, not the value of discharging stored energy): confusing on a dashboard, revisit.

v0.3 (29 Nov 2026): **plan -> windows -> load follower** (maintainer's proposal). The DP plans
energy per quarter on a forecast; execution as a fixed power per quarter exports when the real
load is lower and scatters single quarters on price plateaus. `core/dispatch.py` turns the plan
into windows: planned discharge quarters plus neighbours within `window_tol_ct` (default 1 ct)
of the cheapest planned one (and still worth more than keeping the energy), with a SOC floor =
planned SOC after the window; same for PV absorb windows (ceiling). Idle quarters absorb
unforecast PV surplus when `p_exp < stored_value x eta_rt` (capacity kept free if negative export
prices lie ahead). `core/follow.py` (LoadFollower) computes the setpoint from live P1 + battery
power: cover the load up to the cap, never export battery energy, never grid-charge in follow
mode, bias 25 W, deadband 50 W, stop at floor/ceiling. Shadow: `sensor.powerplanner_setpoint`,
nothing is written. Backtest `--load forecast --execution follow` (2027 rules, Jan-Oct 2026,
hourly data, eta 0.85; results in the maintainer's answer of 29 Nov): see table below.

| 2027, Jan-Oct | fixed power | windows + follow | + opportunistic PV absorb |
|---|---|---|---|
| oracle load | EUR 196.3 | EUR 202.2 | EUR 202.3 |
| forecast load (7-day median, no PV forecast) | EUR 137.6 (87 kWh battery->grid) | EUR 149.8 | **EUR 182.3** |

2026 rules (netting), forecast load: fixed EUR 88.8, follow + absorb EUR 90.6. Nov 2026 (17.6 d,
winter): EUR 3.67 vs 3.68, but fixed pushed 1.35 kWh battery energy to the grid, follow 0.
Window tolerance 0.5 / 1 / 2 ct: EUR 149.9 / 149.8 / 149.3 (insensitive; 1 ct kept).
Without a PV forecast the fixed plan misses most PV; opportunistic absorb recovers ~EUR 33 of
the ~EUR 59 forecast gap. Remaining gap to oracle ~EUR 20: forecast quality (roadmap 4).
Rerun with EB 2027 = 8.80 ct (29 Nov): no battery EUR 1217 (2026 rules EUR 1038), fixed EUR 136.9,
follow EUR 180.0, oracle follow EUR 199.3.
Quarter data cannot show within-quarter effects (heat-pump cycling while discharging at fixed
power exports for minutes); raw P1 history is needed for that.

v0.4 (29 Nov 2026), phase B started: **active control behind an explicit switch.**
- Architecture: one global controller (`core/follow.py`, the P1 load follower) decides the
  setpoint in W; a battery connector only translates W into device writes.
  `connectors/marstek_control.py` (fonske package): RS485 control enable, forcible power
  (42020/42021), forcible mode (42010 stop/charge/discharge). Several units: setpoint split in
  proportion to each unit's limit. Every write is verified against the register read-back
  sensors after 45 s (the package's selects/numbers are optimistic); mismatch -> re-send,
  `sensor.powerplanner_control` = mismatch.
- `select.powerplanner_operating_mode` shadow | active (default shadow). Active is refused
  (with reason) if a unit lacks control entities or a foreign controller is on
  (`switch.omnibattery*`, single writer). Back to shadow, integration unload and HA stop ->
  forcible stop, power 0, RS485 control left enabled (battery idles; it does not fall back to
  its own work mode, whose manual schedule is unverified). No plan / stale data -> safe mode
  (IDLE = stop, SELF_CONSUME = follow both directions); meter unavailable -> 0 W.
- `select.powerplanner_controller_response` aggressive | balanced | smooth: bias 10/25/50 W,
  deadband 20/50/100 W, ramp 2500/800/300 W per step, EMA smoothing 1.0/0.6/0.3, evaluate every
  2/5/15 s. Starting values; tune once the Marstek's response latency is measured.
- Config entities (EntityCategory.CONFIG, live, no reload): operating mode, response,
  min_margin, window tolerance, wear, eta_rt. Derived/internal values are DIAGNOSTIC (margin
  now, stored cost, terminal value, efficiency, horizon end, PV forecast, shadow agreement,
  plan). Main sensors: mode, setpoint, control, planned power, reason, explanation, stored
  value, expected savings.
- Power limits now come from the read-back sensors `sensor.marstek_<u>_max_(dis)charge_power_number`
  (config entry v3 migrates).
- Still unverified before relying on it: forcible-command expiry (watchdog) when HA crashes
  hard (no stop event), device response latency, minimum write interval / flash wear.

Test environments (29 Nov 2026): `.venv` (Python 3.9, core), `.venv-ha` (3.13, HA 2026.2 harness),
`.venv-ha314` (Python 3.14, pytest-homeassistant-custom-component 0.13.375 = HA 2026.10.4, the
newest harness on PyPI; 94 tests pass). `tests/docs` runs the dashboard's apexcharts
data_generators in node (ARM Homebrew node; the x86 one in /usr/local does not run).
Raw P1 history (DSMR power ~every 2 s, battery AC power, SOC, counters) for 19-29 Nov 2026 is in
`fixtures/raw/p1/` (gitignored), fetched read-only via `/api/history/period`; basis for a
within-quarter backtest (heat-pump cycling vs fixed power). The recorder keeps 10 days: fetch
again before it is purged.

TODO (agreed 29 Nov 2026): **generic battery-control connector.**
- Interface `BatteryController`: `apply(watts, force)`, `stop()`, `release()`, `verify()`,
  `missing_entities()`, `status()`. The coordinator only talks to this interface and picks the
  implementation by `control["type"]` (now hard-wired to `MarstekController`).
- Generic entity-mapping implementation: mode select with option names for stop / charge /
  discharge, charge and discharge power numbers (or one signed number), optional "external
  control" select, optional read-back sensors.
- Per brand only a preset (entity mapping), like `marstek_control()`. Own implementation only
  for different protocols (e.g. a command timeout that must be re-sent).
- Proposal (maintainer decides): active control without read-back is allowed with a visible
  warning on `sensor.powerplanner_control`; presets for known brands keep read-back required.
- Do after the Marstek has run actively for a few evenings.

v0.4.1 (29 Nov 2026):
- **README example days** (`tools/examples.py`, charts by `tools/readme_charts.py` into
  `docs/img/`, light + dark): thin margin, two peaks (40/60/87 ct), sunny 2027 day, negative
  prices. `tests/tools/test_examples.py` asserts what the README says. Found while building
  them: on a negative-price day the battery can only free what the house uses before noon
  (no grid discharge), so most surplus is still exported at a negative price; curtailment is
  the missing lever. `HOLD_FOR_LATER_PEAK` between equal-price quarters: accepted by the
  maintainer (factually a later quarter of the same peak; live, the window explanation is
  shown). Late charging on exactly flat prices is an artefact of synthetic examples (real
  quarter prices rarely tie); no tie-break rule. Real risk instead: charge taper near full SOC
  (unverified for the Marstek) -> measure on an active evening and, if present, model charge
  power as a function of SOC.
- **Outdoor temperature** (`core/temperature.py`, backtest `--temp`): daily net load vs
  heating degree days (base 16 C) on `sensor.openweathermap_temperature`, Jan-Nov 2026:
  2.7 kWh per degree day, R^2 0.79. A rolling 28-day fit (self-disabling without a usable fit)
  improves the forecast in the heating season (hourly MAE -10 %, daily error -26 % Jan-Mar) and is
  neutral in summer, but **changes the money by nothing**: 2027 follow EUR 179.25 vs 179.99,
  2026 EUR 90.08 vs 90.60, Nov unchanged (oracle temperature, so an upper bound). Reason: in
  winter the peak load exceeds what a 1000 W / 4.5 kWh battery can deliver anyway; in summer
  the fit is off. Not wired into HA. Revisit for flex loads (heat pump shifting) or a bigger
  battery.
- Surplus inside a discharge window is not absorbed (follower goes to 0 W). Measured (backtest
  metric, 2027 rules, Jan-Oct): 24.5 of 795 kWh export would have fit in the battery, worth at
  most EUR 0.48 (oracle load: 5.8 kWh, EUR 0.01). Discharge windows sit at dear hours, solar
  surplus at cheap ones. Maintainer: not worth building.
- Marstek controller: RS485 enable is re-sent only after `VERIFY_AFTER_S`, not on every
  follower step while the read-back still lags (was a write every 5 s for up to 30 s).

v0.4.2 (29 Nov 2026): **standby loss** (`core/standby.py`).
- Measured on the reference install: idle 28-29 Nov, SOC 41.5 -> 38.1 % in 24.3 h at 0 W AC =
  **7.2 W** (0.17 kWh/day); old-EMS period 6.8-7.8 W in 7 idle stretches. Above the floor it comes
  from the stored energy; at the floor the device recharges itself from the grid (maintainer:
  to ~14 %, vendor specific, **unverified**: the history shows 12 -> 11 % and then 8.5 h at 11 %
  without a visible charge; integer-% SOC there).
- Estimator: idle stretches (|AC| <= 15 W, >= 3 h, clear of the floor), hours-weighted SOC drop,
  >= 6 h total. Coordinator re-measures every 6 h from the recorder (7 days, per unit, summed);
  `sensor.powerplanner_standby_loss` (diagnostic, W, attributes idle hours/stretches/units).
- Planner: `BatterySpec.standby_w`; above the floor the cost-to-go is read a fraction of a SOC
  step lower (linear interpolation), at the floor import price / eta_c is charged per quarter.
- Backtest (`--standby-w 7.2`, `--plan-standby`), forecast load, follow, eta 0.85:

| Jan-Oct 2026 data | no drain | drain, planner ignores | drain, planner knows |
|---|---|---|---|
| 2027 rules | EUR 179.99 | EUR 168.27 | EUR 168.00 |
| 2026 rules | EUR 90.60 | EUR 76.98 | EUR 77.41 |
| Nov 2026 (17.6 d) | EUR 3.68 | EUR 2.44 | EUR 2.48 |

  The drain is a real cost of owning the battery (~EUR 12-14 per 10 months, 51 kWh), but planning
  with it changes nothing: the loss is paid either way, only from stored energy or from the grid
  at a similar price. Kept in the planner because it makes plan cost and stored_value honest.
- Caveat: the 85 % lifetime round-trip sensor (discharged / charged) already contains part of the
  drain, so eta 0.85 plus explicit drain double counts a little (conversion efficiency is higher;
  needs the commissioning date to separate).
- Battery-size backtest (29 Nov, 2027 rules, Jan-Oct, forecast load, follow, no drain): 1-4 units
  EUR 180 / 244 / 264 / 278; 2500 W per unit adds nothing. Each extra unit also drains ~7 W
  (~EUR 14/year), so the 2nd unit nets ~EUR 60/year (~17 years on EUR 1000, price unverified).
- Rerun 5 Dec with drain 7 W per unit, eta 0.87, wear 3.88 ct, hourly replan (Jan-Oct, 303 days),
  gain incl. wear / cash before wear: 2027 rules 1-3 units EUR 174/232/244 (cash 207/282/302),
  2026 rules EUR 83/119/135 (cash 110/161/183). Marginal cash per 10 months (2027): unit 1 207,
  unit 2 +75, unit 3 +20. Expensive days (3-4 Dec, measured load): unit 2 +EUR 2.25/day, unit 3 +2.00.

v0.4.3 (29 Nov 2026): **measured round-trip efficiency** (`core/efficiency.py`), no user input.
- Energy balance over a window: `charged x eta_c - discharged / eta_d = dSOC + drain`, solved for
  eta; no commissioning date or start SOC needed. The drain subtracted is the planner's
  standby_w, so losses are counted once (standby 0 W -> drain stays inside eta, also consistent).
- Coordinator: last 10 days of counter + SOC history (recorder purge default), units summed,
  re-measured every 6 h. Usable only with >= 8 kWh charged, >= 4 kWh discharged, plausible
  (0.60-0.99), band <= +-0.02 (SOC resolution, standby +-1.5 W per unit); otherwise the setting.
  `select.powerplanner_efficiency_source` measured (default, setting = fallback) | manual.
  `sensor.powerplanner_efficiency` shows source, setting, measured value + range, window, kWh.
- Reference install: lifetime (~25.5 days) 0.873 +- 0.005 with 7.2 W drain (0.852 without);
  independent window 19-28 Nov (59 kWh charged) 0.871 +- 0.007 (0.847 without). The configured
  0.85 was the lumped value. Counters assumed AC side (unverified).
- New users: neither standby nor efficiency needs to be known; both start at 0 W / setting and
  switch to measured values once the history allows.

v0.4.4 (30 Nov 2026): idle quarters explain what happens to unforecast PV surplus
(`Dispatch.note`, appended to `sensor.powerplanner_explanation`, `surplus` attribute on the
setpoint, setpoint reason `export_better` while P1 exports on purpose), e.g. "PV surplus is
exported: export 39.3 ct >= stored value 39.5 ct x eta 0.87 = 34.4 ct" (netting until 2027).
First active morning (30 Nov): a Supervisor-user client (Node-RED or n8n add-on) set RS485 control
to disable every 5 minutes (logbook `context_user_id`); the verify loop re-enabled it after
10-20 s each time. Single-writer violation not caught by the `switch.omnibattery*` check.

v0.4.5 (30 Nov 2026): **past next to plan on the dashboard.** The shadow log (7 days, Store) now
also keeps reason, DP power, export price, stored value, SOC at start, window kind and the
measured grid energy (P1 samples from the follower tick, step-wise, gaps > 120 s skipped, shown
only with >= half a quarter sampled). `sensor.powerplanner_history` (attributes not recorded)
publishes quarters and segments since yesterday 00:00 local. Dashboard (revised 30 Nov after a
headless-Chrome render with the installed apexcharts-card): three aligned charts (prices + windows,
battery power + net load, SOC), 12 h back to 24 h ahead, one `apex_config.yaxis` object per chart
(the card's `yaxis:` list multiplies `minWidth` per series), no `chart.group` (it copies options
between charts), reset range via `EVAL:` xaxis min/max; charge orange / discharge green; words
instead of +/- in the tables; a "What happened today" table (planned vs measured kWh per block).

v0.4.6 (5 Dec 2026): **realised savings** (`core/savings.py`).
- Per quarter from the meter registers (import/export deltas, now logged in the shadow log next to
  the battery counters; P1 samples only as fallback when >= 90 % of the quarter was sampled):
  actual = p_imp x import - p_exp x export; baseline = same net load (import - export + discharged -
  charged) without battery, netted per quarter; saving = baseline - actual - wear x discharged.
- Per local day: baseline, actual, wear, saving, kWh and average prices, missing quarters, SOC-adjusted
  saving (SOC change x the day's terminal value) and a hindsight replay of the complete day by the same
  planner (min_margin 0) -> `score_pct`. Days are stored (400) beyond the 7-day shadow log.
- `sensor.powerplanner_savings_today` (resets at midnight) and `sensor.powerplanner_savings_total`
  (state_class total, EUR; HA statistics give per day/month/year), attribute `days` (last 31,
  not recorded). Dashboard section "Savings": statistics-graph per day + day table.
- Checked on the measured 3-4 Dec quarters: EUR 3.153 / 1.713, identical to `tools/backtest.py`
  "recorded"; hindsight 105 % / 94 %.
- Live incident 1-2 Dec: the Pi's ser2net did not start its port after a reboot (multi-line
  `connector` in ser2net.yaml), DSMR unavailable for 40 h, control silently at 0 W while
  `sensor.powerplanner_control` said "following plan" (13.7 kWh planned charging, 0 done). Fixed on
  the Pi. Visibility fixed (v0.4.7): `sensor.powerplanner_control` state `no_data` with the reason
  ("grid meter unavailable since 1 Dec 01:36: battery idle (0 W), plan not executed"), the same text
  as a plan warning (dashboard "Now" card), a persistent notification after 10 min (`MISSING_NOTIFY_S`)
  that is dismissed on recovery. The last valid value is still held 15 min first, so the
  notification comes ~25 min after the meter drops. The safety rule stays: no charging or
  discharging without the meter.

v0.5.0 (5 Dec 2026): **sizing mode** (no battery yet) and refactor.
- `core/simulate.py`: the backtest simulation moved out of `tools/` (HACS ships only
  custom_components); `tools/backtest.py` keeps CSV, log and report. Output byte-identical.
- `core/sizing.py`: hourly history -> quarters (energy / 4, price gaps <= 3 h bridged), 1..N units of a
  `BatteryType` (price, kWh, W, cycles, DoD, calendar years, eta, standby W), 2026 rules (netting) and
  2027 rules (market recovered with 2026 components, re-priced), forecast load + follow, re-plan hourly,
  SOC step 0.05 kWh per unit (equal run time per size). Per size: cash/yr, extra vs one unit less,
  incl. wear, cycles/yr, life = min(calendar years, cycles / cycles per year), payback, lifetime net;
  `recommended_units` = best lifetime net (> 0). Fewer than 14 covered days: error instead of a number.
  Validated: 1 unit, Jan-Oct, 2027 rules EUR 173.31 vs backtest 173.96 (covered days vs span).
- Sources: Tibber statistics (`tibber:energy_consumption/_totalcost/_production_<home>`, imported by the
  Tibber integration, up to 5 years; price = cost / consumption, 0.3-1.7 ct below the price sensor on
  the reference install) or meter counters + an all-in price sensor's hourly mean.
- Found on the real Tibber history (Dec 2025-Nov 2026): 1001 hours had feed-in but no consumption, so
  cost / consumption gave no price; 259 were skipped, with them most of the feed-in (1221 of 1753 kWh
  sat in priceless hours). Fix: profit / production in those hours (= price sensor - 2.48 ct sales fee
  in 2026, equal in Dec 2025, checked on 1903 hours).
- HA: config flow starts with a menu (setup | sizing); one planner entry plus one sizing entry
  (`single_config_entry` removed, planner limited in the flow). `SizingCoordinator` runs in an executor at
  start-up (no result or older than 7 days), weekly and via `button.powerplanner_sizing_run`;
  `sensor.powerplanner_sizing` (state = recommended units under 2027 rules, attributes = tables,
  coverage, status/progress). Docs: `docs/sizing.md` (sources, limits, dashboard card).

v0.5.1 (5 Dec 2026): dashboard split for overview (maintainer: "a dashboard is for overview").
Overview view: state, three charts, "Coming up" (non-IDLE blocks, one line; if none, the first
block's explanation, failure 7), savings. Details view (`docs/powerplanner-details-view.yaml`): plan
in blocks with explanations, today, savings per day, diagnostics. Plan quarters carry `explanation`;
the price and battery charts show it in a custom `EVAL:` tooltip that reads
`document.querySelector('home-assistant').hass` (checked in headless Chrome; past quarters show
measured vs planned and the reason code in words).

v0.5.2 (12 Dec 2026), review of 2-12 Dec live data (EUR 5.98 in 13 days; 76-91 % of hindsight on the
dear days; charge power within 1-2 % of the command; BMS charge-current limit 100 -> 80 -> 50 A only
near full, so no taper at 1.5 kW):
- Efficiency measured only between two arrivals at full charge (`full_charge_window`): a window ending
  at 15 % SOC gave 0.927 (used live, made 30 -> 39 ct cycles look worth 3.1 ct); full-to-full pairs
  gave 0.85 / 0.88 with 6.7 W standby. UX trap found: the maintainer had set `eta_rt` 0.87 believing it
  was used, but the source select was still `measured`; README now says `eta_rt` is only the fallback.
- Counter readings survive a restart (`shadow_counters` in the store): each HA restart lost one quarter
  and with it the day's hindsight score (6, 9, 11 Dec).
- Shadow agreement compares with the DP power, not the executor cap (it showed 20 % "short").
- Discharge bias x `export_bias_factor` (1 with netting, up to 3x when exported battery energy is worth
  little): measured 1.4 of 25.7 kWh battery energy exported during discharge (heat-pump swings), ~2.5 kWh
  import while the battery could give more. Starting values; tune in Jan 2027 on real export prices.
- PV-surplus note only while `sun.sun` is above the horizon.
- Frank Energie Slim Handelen: not for the Marstek (no integration per several secondary sources,
  unverified with Frank); it would also hand control to Frank (single writer).

v0.5.3 (13 Dec 2026): savings per day with **inventory accounting** (maintainer: yes). Charging adds
its cost to a stock (import price, export price when the house had a surplus), every DC kWh that
leaves the battery (discharge, losses, standby drain) is expensed at the stock's average cost; the
stock follows the measured SOC and restarts (valued as if charged now) after unknown SOC or a jump
> 0.5 kWh; persisted with the counter snapshot. Why: Friday 11 Dec showed -EUR 0.30 for 2 kWh bought at
30 ct and used on Saturday. Also found: the first bar of the statistics graph (Sun 6 Dec, EUR 1.35)
held only the evening, because the sensor appeared at 16:20 after the night's charging (real day:
EUR 0.03); idle days show about -EUR 0.06 = the battery's own 7 W standby.

v0.5.4 (20 Dec 2026), review of 13-20 Dec live data:
- Behaviour correct: active control stable (RS485 never dropped, 0 read-back mismatches, no sensor
  dropouts), no lost quarters over 3 HA restarts. Idle on 15, 16, 18-20 Dec is right: the day's
  spread never beat cheapest / 0.87 + wear 3.9 + margin 3 ct (e.g. 18 Dec 29.5 -> 35.9 ct, needed 40.8).
- **Inventory upgrade bug fixed:** v0.5.3 started the pool mid-day 13 Dec with the energy already stored
  (charged at 26 ct, paid on the cash basis) valued at the then price (~32 ct) and expensed it again on
  14 Dec: EUR -0.70 in the total (stored days not corrected). Now: the anchor is credited when earlier
  quarters were measured (upgrade), not on a new install; unknown SOC keeps the pool; a jump > 0.5 kWh
  writes a loss off at average cost, a gain is added uncredited. Invariant test: booked sum = pool.
- BMS SOC recalibration seen: 17 Dec 03:38 SOC 77.7 -> 100 % while charging; counters and SOC had
  agreed before, so the BMS under-reported ~1.1 kWh and "12 % floor" was not empty. Explains the 246 %
  hindsight score that day. The planner cannot see this drift; the BMS only fixes it at full charge.
- Holding a charge for a day costs ~7 %: 2.23 kWh in on 13 Dec, 1.61 out on 14 Dec (eta 0.87 + 30 h at 6.5 W).
- PV-surplus note is conditional ("If there is PV surplus, it is ..."); the setpoint `surplus` attribute only
  while the net load is negative (it showed "is exported" at 2.1 kW import).
- Modbus log: ~1500 "transaction_id mismatch" per 2 h on Marstek registers after a restart, harmless so
  far (no dropouts, no mismatches); the Ecoforest heat pump (unit 17) may share the gateway (unverified).

TODO (agreed 20 Dec 2026): **load/PV forecast quality (known gap 1).** Measured first (21 days, rolling
7-day profile vs measured hourly net load, Nov-Dec 2026): bias +0.075 kWh/h (over, not under), MAE
0.57 kWh/h of ~1.5 (heat-pump noise); hourly mean instead of median is not better (+0.11, 0.56); only 9
export hours in a month, so the double PV subtraction is ~1.2 kWh/day in winter and matters mostly in
spring/summer. Upper bound of the whole item: backtest forecast vs oracle load ~EUR 20 per 10 months
(2027 rules, follow + absorb). Steps, each measured before the next:
1. Log the forecast with the plan: per quarter the forecast net load and PV share at plan time in the
   shadow log; `sensor.powerplanner_history` gets `forecast_load_w`, a forecast-error attribute (bias,
   MAE per hour band, last 7 days). Gives live evidence and a dashboard line forecast vs measured.
2. `tools/forecast_eval.py`: rolling evaluation on Jan-Nov 2026 hourly + Dec data: bias/MAE per hour,
   sunny vs dull days, and money via `core.simulate` per variant (2026 and 2027 rules).
3. Variants: (a) no double PV: profile on estimated load = net + PV estimate of those past days (the
   recorded forecast totals spread the same way), no clipping at 0, plan net = profile - PV forecast;
   (b) median / mean / trimmed mean, 7 vs 14 days, weekday vs weekend; (c) PV calibration factor from
   export hours (lower bound of real PV). Temperature dropped: no gain at 1 kW or 2.5 kW even with
   measured temperature (20 Dec backtest: forecast gap EUR 19 -> 29 when the cap stops binding, all of
   it in Mar-Sep, i.e. PV).
4. Load P50/P90 from the residual quantiles per hour; published (sensors, dashboard band), P90 only for a
   morning-coverage check, the DP keeps planning on P50.
5. Acceptance: a variant ships only if it gains >= EUR 3 per 10 months in the backtest (2027 rules) or
   lowers bias without losing money; otherwise documented and dropped.
6. HA wiring, core + HA tests, docs. Afterwards: README update with new example charts that show the
   forecast (maintainer's request).
Done 20 Dec: steps 1 (forecast logged per quarter, `forecast_error`, dashboard line), 2 (`tools/forecast_eval.py`),
4 (P10/P90 band per quarter; the morning-coverage check was dropped: the DP already picks the dearest
quarters) and absorb-window grid top-up. Results Jan-Oct 2026, hourly, follow, eta 0.87, wear 3.88, SOC-adjusted
EUR, PV from Open-Meteo irradiance x k (k 3.4; k 2.4 in brackets), irradiance files and location not in the repo:
| variant | 2026 1000 W | 2026 2500 W | 2027 1000 W | 2027 2500 W | day 10-16 bias kWh/h |
|---|---|---|---|---|---|
| oracle | 86.6 | 99.2 | 193.1 | 202.4 | |
| median7-pvfc (live today) | 75.9 (77.8) | 86.7 (91.2) | 177.8 (179.0) | 185.6 (187.1) | -1.05 (-0.65) |
| trim14-signed (no PV forecast) | 81.6 | 96.1 | 180.8 | 186.6 | -0.01 |
| trim14-pvaware-fc | 82.6 (83.4) | 95.2 (96.3) | 182.4 (182.0) | 188.7 (187.9) | +0.09 (+0.08) |
trim14-pvaware-fc = 14-day trimmed-mean profile of net load + the PV forecast logged for those past
hours (live has no PV actual), minus today's PV forecast. Beats live today in every cell (+0.9 to +8.4),
passes step 5; chosen. Live needs 14 days of logged PV forecast before the profile is fully corrected.
Wired in v0.5.5 (`core.forecast.LIVE_PROFILE`, `PVHistory` in the store as `pv_history`, seeded from the
quarter log). Sizing mode keeps the 7-day median (no PV forecast in history).

v0.5.6 (21-23 Dec 2026): dashboard on apexcharts-card 3.2 (`[[[ ]]]`, rangeArea band, windows hatched and
actions solid, battery power as a stepped area: columns padded the time axis and shifted that chart);
`tools/dashboard_screenshot.py` renders the README image from an example day. Prices fetched every quarter
from 13:00 (Tibber had tomorrow at 13:15-14:30). Price foresight measured (Jan-Oct 2026, 1000 W): perfect
knowledge of 1-2 more days adds EUR 1.1-1.2 under 2026 rules and loses EUR 6-8 under 2027 rules (longer
horizon plans on the load forecast too far ahead; not chased), although the cheap-hour level rose > 10 ct
overnight on 17 of 300 days: tomorrow is published at ~13:00, before the cheap evening and night. No price
forecaster.

v0.5.7 (30 Dec 2026): **RS485 control checked while idle.** Verified on the reference install: writing the
Marstek work mode (43000) makes the firmware disable RS485 control within 1 s; enabling RS485 control sets
the work mode to anti-feed (1) within the same second. So anti-feed is the companion state of RS485
control, not a foreign write (that explained the "anti-feed" read-back found in the 30 Dec review).
Gap found: RS485 was only checked and re-enabled before a charge/discharge, so with the battery
idle (stop) and RS485 disabled by someone else, control said "following plan" while the battery
ran its own work mode. Now `stop` also keeps RS485 enabled, `verify()` checks it in every mode
(`mismatch`, reason "RS485 control off", re-sent after the 45 s read-back window), and the control sensor
updates when its state or reason changes, not only when the setpoint changes. Generic rule for the
`BatteryController` TODO: `verify()` covers every mode, stop included.
Same review: the standby estimate fell to 1.0 W (idle stretches at 68-100 % SOC show no SOC drift;
stretches ending at 11-12 % show 5.5-6.8 W but are excluded by the floor clearance), which pulls the
measured eta to 84.3 % (~89 % with 6 W). Open, maintainer decides.

Full-year backtest (23 Dec 2026, README numbers): hourly long-term statistics fetched read-only via
`recorder/statistics_during_period` (meter counters go back to Mar 2023, the price sensor to 18 Nov 2025,
so one priced year), battery AC power from the old EMS entity until 28 Nov 18:00 and `marstek_m1` after,
0 W before Nov 2026. 15 Dec 2025 - 15 Dec 2026 (Open-Meteo irradiance range), 366 days, ~9 days without
price skipped. `NL_2025` (EB 10.154 ct excl. VAT, **unverified**) added to recover Dec 2025 market prices.
No battery EUR 1869 (2026 rules) / 2037 (2027 rules). Gain incl. wear, SOC-adjusted, follow, eta 0.87,
standby 6.5 W:

| variant | 2026 1500/1000 | 2026 2500/2500 | 2027 1500/1000 | 2027 2500/2500 |
|---|---|---|---|---|
| oracle | 97.4 | 110.9 | 206.8 | 217.9 |
| median7-pvfc (v1) | 84.5 | 95.3 | 192.4 | 201.5 |
| trim14-pvaware-fc (v2, live) | 92.6 | 105.9 | 197.6 | 204.8 |

Forecast accuracy over the year (bias / MAE kWh/h): v1 -0.36 / 0.57 (day 10-16 -0.84), v2 -0.02 / 0.44
(day 10-16 +0.05). Older years need prices: Tibber statistics (cost / consumption) or EPEX + tariff
components of those years (not done).

TODO (later, maintainer 20 Dec 2026): support and integration tests for other battery systems (builds on
the generic `BatteryController` TODO above: presets per brand, HA tests per preset with fake entities).

Known gaps (next steps):
- Load profile: fixed in v0.5.5 (estimated load = net + logged PV forecast, 14-day trimmed mean);
  the PV forecast itself is still a daily total spread by sun elevation. Planned discharge shows
  ~922 W instead of 1000 W (SOC-grid quantisation, same root cause as the label flapping).
- Load/PV forecast (backtest uses perfect foresight); P50/P90.
- Tariff profile: wired (`tariff_mode`, `core.tariff.nl_profile`); still to confirm against a real
  2027 invoice (export VAT, behaviour when the monthly subtotal turns negative).
- Terminal value can become 0 on low/negative-price horizons (violates "never zero"); needs
  typical next-day shape.
- SELF_CONSUME vs DISCHARGE label flips due to SOC-grid quantisation; mode derivation needs a
  tolerance or a controller-level merge.
- Not yet: `alternatives_considered`, plan stability/replan_threshold (17), efficiency per power band.
  Done: stale prices -> safe mode and blips held (12, HA tests), stop on HA stop/unload (23);
  unverified: whether a forcible command expires if HA crashes hard (no stop event).
- Sizing: only Tibber statistics and price-sensor statistics as price history (EnergyZero/EasyEnergy
  depth unverified); hourly data; 3 units can score below 2 (standby 7 W/unit plus a 0.15 kWh SOC
  step); calendar life default 10 years is an assumption.

## 11. Open questions for the maintainer

Decided: OmniBattery disabled (28 Nov 2026); SELF_CONSUME and NET_ZERO merged; wear = user value or purchase price / (warranty
cycles x usable kWh); power limits come from the connector; group limit out of scope v1;
license MIT; billing per quarter (EPEX); `git init` only once the foundation is agreed.

Still open:
- Calendar warranty (years, end-of-life capacity) of the Venus E 3.0, to judge whether wear is
  cycle- or calendar-limited. Now also the sizing default (`unit_calendar_years` 10, assumed).
- Are the Marstek lifetime counters AC or DC side?
- What does the device do when RS485 control is disabled with work mode `manual` (schedule 43100-43129 contents)?
- VAT on export in 2027 (Tibber mail says "without VAT"; example invoice nets it) and when the
  monthly subtotal turns negative: confirm with the first real 2027 invoice.
- Strategy label set (section 3).
- Cheapest "safe mode" preference: SELF_CONSUME or IDLE?
