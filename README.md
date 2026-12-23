# Powerplanner for Home Assistant

**A home battery should only move energy when it pays.** Powerplanner plans every 15-minute
price interval with real prices, counts conversion losses and battery wear, and tells you in
plain words why it charges, discharges or does nothing.

## The problem

**1. Netting (saldering) ends in the Netherlands on 1 January 2027.** Until then an exported kWh
is worth the full import price. After that it earns only the market price. In a supplier's
example invoice import costs about 23.5 ct/kWh, while export earns 3.3 ct. Every kWh of solar
that goes to the grid at noon and is bought back in the evening then costs about 20 ct.

**2. Dynamic prices have peaks.** Evenings are expensive and nights are often cheap. Moving
consumption from the peak to the valley (load shifting) can save money.

**3. But a battery is not free.** A round trip loses about 15 %, and every discharged kWh wears
the battery (about 4 ct/kWh for a EUR 1000, 6000-cycle unit). Many battery controllers ignore
this, so they move energy for nothing or at a loss.

Example: an off-the-shelf controller in an example household over 17 days in November 2026.
- It charged at 38.1 ct on average and discharged at 44.9 ct, a ratio of 1.18. At 83 %
  efficiency it needs 1.20 just to break even, so every cycle lost money.
- It charged and discharged in the same quarter 127 times.
- It ended **EUR 4.54 worse than doing nothing**. On the same data Powerplanner came out
  EUR 3.23 ahead.

## What Powerplanner does

Three jobs, in this order:

1. **Store solar instead of exporting it** when it is worth more later (this matters most from 2027).
2. **Shift load** from expensive to cheap quarters, but only when the spread beats losses and wear.
3. **Otherwise do nothing, and say why.** No pointless cycling and no charging at
   whatever price just to stay full.

Every decision uses one rule, with every term visible:

```
margin = discharge price - charge price / round-trip efficiency - wear
act only if margin > minimum margin (default 3 ct/kWh)
```

Example, 28 Nov 2026: cheapest quarter 33 ct, dearest 41 ct, efficiency 83 %.
33 / 0.83 = 39.8 ct, which leaves a margin of 1.2 ct before wear. Powerplanner stays idle and
publishes the reason: `IDLE_MARGIN_TOO_LOW: margin 1.2 ct < min_margin 3 ct`. The planner
never shows an empty plan without a reason.

The planner looks ahead over all known prices (today, plus tomorrow from about 13:00). It accounts
for the household's load, the solar forecast and the battery's power limits. It holds energy
for a later, more expensive peak instead of spending it at the first quarter that looks good.

## How it runs: plan, windows, follow the meter

1. **Plan** (every quarter): a dynamic program decides how much energy should move in each
   quarter, using prices, a load forecast and the solar forecast. The load forecast is a 14-day
   profile per hour of the household's load: the meter only shows load minus solar, so the solar
   forecast logged for those past hours is added back first, and today's solar forecast is
   subtracted once (subtracting it from a history that already contains solar underestimated
   daytime load by about 1 kWh per hour on sunny days).
2. **Windows**: the plan becomes discharge and solar windows. A window holds the planned
   quarters plus neighbours whose price is within a tolerance (default 1 ct), and an energy
   budget: the battery level the plan wants to keep afterwards.
3. **Follow the meter** (every few seconds): inside a window one controller covers the
   household's load from the grid meter up to the power limit, and never pushes battery energy
   to the grid. In a solar window it charges from surplus; when the sun delivers less than
   planned it tops up from the grid only if a grid kWh is worth storing at that price. Outside
   windows it stores unforecast solar surplus when that is worth more than exporting it.

Why not just send the planned power per quarter? The forecast is never exact. A fixed power
exports whenever the real load is lower, and on a plateau of similar prices the plan scatters
single quarters. Following the meter inside a window avoids both.

## Example days

Four days that the test suite checks (`tests/tools/test_examples.py`), so these pictures show
what the planner really does. Prices are all-in import prices; export follows the Dutch
tariff of the date. Battery: 5.12 kWh, 12 % floor, 1500 W charge, 1000 W discharge, 85 %
round trip, wear 4 ct/kWh, minimum margin 3 ct.

How to read them:

- **Top panel, prices:** import price, export price, and **stored value**, the price one more
  kWh in the battery is worth from that moment on. The battery discharges when the import
  price minus wear is above the stored value, and charges when the price after losses is
  below it.
- **Middle panel, power:** the bars are the plan. Inside a hatched window the controller
  follows the real meter instead, so live it covers the actual load and not exactly the bar.
- **Bottom panel:** the energy stored in the battery.

**1. Thin margin: do nothing, and say why.** The cheapest quarter is 33 ct and the dearest
41 ct. After losses and wear, moving a kWh would lose money. The battery stays idle and every
quarter carries the reason with the numbers, so you can tell "correct" from "broken".

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/example_thin_margin_dark.png">
  <img alt="Thin-margin day: prices between 33 and 41 ct, battery idle all day with reason IDLE_MARGIN_TOO_LOW" src="docs/img/example_thin_margin_light.png">
</picture>

**2. Two peaks: use the morning peak too, refill in between.** The day costs 40 ct, except
60 ct from 07:00 to 09:00 and 87 ct from 17:00 to 21:00. A kWh charged at 40 ct costs
40 / 0.85 + 4 = 51 ct when delivered, so both peaks pay.
- It charges just before 07:00, empties in the morning peak and refills in the afternoon
  (as late as possible, so solar gets the first chance).
- In the evening the 1000 W limit sets the pace, not the battery size.
- Without the cheap afternoon it would keep the morning charge for 17:00.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/example_two_peaks_dark.png">
  <img alt="Two-peak day: charge before 07:00, discharge 07-09, recharge in the afternoon, discharge 17-21" src="docs/img/example_two_peaks_light.png">
</picture>

**3. Sunny day after netting ends.** From 2027 export earns the market price (6-14 ct here)
while import costs 19-32 ct.
- The battery covers the night, then lets the small morning surplus go: exporting at 14 ct
  beats storing it, because a cheaper surplus at 6 ct follows.
- It fills from the midday surplus and covers the evening. It never charges from the grid and
  never discharges into it.
- What is left at midnight is kept on purpose. At 00:00 tomorrow's prices are unknown; at
  about 13:00 they arrive and the next plan spends it in the night.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/example_solar_2027_dark.png">
  <img alt="Sunny 2027 day: battery fills from midday solar surplus and covers the evening load" src="docs/img/example_solar_2027_light.png">
</picture>

**4. Negative prices at noon.** From 11:00 to 15:00 the market price is below zero, so
exporting costs 5 ct/kWh.
- The battery starts full and covers the night and morning load to make room
  (`FREE_CAPACITY_FOR_NEG_PRICE`).
- It absorbs during the negative hours and is full again for the evening.
- Its stored value drops below zero in the morning. One more kWh in the battery would push
  one more kWh of noon surplus out at -5 ct.
- **Honest limit:** the house only takes about 1.3 kWh before noon, and the battery never
  discharges into the grid, so 7 kWh of surplus still goes out at a negative price. Only
  curtailing the solar inverter avoids that, which is not supported yet.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/example_negative_prices_dark.png">
  <img alt="Negative-price day: battery discharges into night load, absorbs solar during negative prices, discharges in the evening" src="docs/img/example_negative_prices_light.png">
</picture>

Regenerate the pictures after a planner change: `python -m tools.readme_charts` (needs
matplotlib).

## What it is worth (backtest, example household)

Netherlands, Tibber, 4 kWp PV, heat pump, 5.12 kWh battery (1500 W charge, 1000 W discharge),
one year of hourly data (15 Dec 2025 - 15 Dec 2026), measured efficiency 87 %, measured standby
6.5 W, wear 3.9 ct, minimum margin 3 ct, windows + follow the meter. Gain per year versus the same
household without a battery, including wear:

| Rules | Load forecast v1 (until v0.5.4) | Load forecast v2 (now) | Perfect load foresight (upper bound) |
|---|---|---|---|
| 2026 (netting) | EUR 85 | **EUR 93** | EUR 97 |
| 2027 (no netting) | EUR 192 | **EUR 198** | EUR 207 |

- From 2027 the battery mainly stores solar: an exported kWh earns about 3 ct, a stored one
  avoids about 23 ct. Without a battery, the end of netting costs this household about
  EUR 170 a year (EUR 1869 -> 2037).
- Executing the plan as a fixed power per quarter instead of following the meter would have
  pushed 87 kWh of battery energy to the grid (earlier run); following the meter: none.
- With 2500 W charge and discharge instead of 1500/1000 W: EUR 106 (2026 rules) and EUR 205
  (2027 rules).
- The remaining gap to perfect foresight (about EUR 5-10) is forecast quality. Better price
  forecasts are not worth it here: even knowing the next two days' prices perfectly before they
  are published adds about EUR 1 (2026 rules) for this battery, because tomorrow's prices arrive
  at about 13:00, before the cheap evening and night hours.
- 2027 rules as Tibber describes them: export earns the quarter market price (plus VAT on the
  net invoice), no energy tax, no fees, no feed-in costs. Energy tax 2027: 8.80 ct excl. VAT
  (EUR 0.1065 incl. VAT, first band up to 10,000 kWh a year; editable).
- Caveats: 2025-2026 market prices stand in for 2027; about 9 days without price data (mostly
  February) are skipped. Hourly data hides what happens within a
  quarter. There is no solar meter, so past solar in the backtest is estimated from historical
  irradiance (Open-Meteo); the live integration uses the logged solar forecast instead.

## No battery yet? Size one first

Add Powerplanner with **"No battery yet: how many do I need?"**. It replays your own hourly history
(Tibber statistics, or P1 counters plus a price sensor) through the same planner for 1..N units of
the battery you enter (price, kWh, power, cycles, depth of discharge, calendar years), under the
2026 and the 2027 rules, and shows per unit count the saving per year, **what each extra unit
adds**, cycles, payback and the net result over the battery's life. No P1 reader or battery
needed for Tibber customers. Details, sources and limits: [docs/sizing.md](docs/sizing.md).

## What you see in Home Assistant

The device page separates what happens from what you can set.

**Sensors**

| Entity | Meaning |
|---|---|
| `sensor.powerplanner_mode` | Strategy now: IDLE, SELF_CONSUME, ABSORB_PV, CHARGE_GRID, DISCHARGE |
| `sensor.powerplanner_setpoint` | What the battery is (or in shadow mode would be) told now, in W (+ = discharge) |
| `sensor.powerplanner_control` | shadow, active, refused (with the reason), mismatch (the battery did not confirm) or no_data (meter, battery power or SOC unavailable: the battery idles, the reason says since when) |
| `sensor.powerplanner_planned_power` | Power the plan has for this quarter |
| `sensor.powerplanner_reason` / `_explanation` | Stable reason code plus a sentence |
| `sensor.powerplanner_stored_value` | What one more stored kWh is worth from now on (this drives decisions) |
| `sensor.powerplanner_expected_savings` | Plan vs. the same horizon without a battery |
| `sensor.powerplanner_savings_today` / `_total` | Realised saving vs. no battery, incl. wear, from the meter registers and battery counters; the total feeds HA's statistics (per day/month/year), its `days` attribute holds a day table incl. "of best possible" (the day replayed with hindsight) |

**Configuration** (change live, no restart)

| Entity | Meaning |
|---|---|
| `select.powerplanner_operating_mode` | `shadow` (default: plan and explain only) or `active` (control the battery) |
| `select.powerplanner_controller_response` | `aggressive`, `balanced` or `smooth`: how fast the controller follows the meter |
| `number.powerplanner_min_margin_ct` | Minimum gain per kWh after losses and wear (default 3 ct) |
| `number.powerplanner_window_tol_ct` | Price tolerance that widens a window (default 1 ct) |
| `number.powerplanner_wear_ct` | Battery wear per discharged kWh |
| `select.powerplanner_efficiency_source`, `number.powerplanner_eta_rt` | `measured` (default): round-trip efficiency measured between two full charges in the last 10 days; `eta_rt` is only the fallback. `manual`: always `eta_rt` |

**Diagnostic**: margin now, stored cost (what the energy in the battery cost; shown, never
used for decisions), terminal value, efficiency (measured or setting, with
`select.powerplanner_efficiency_source`), standby loss (measured), horizon end, solar forecast,
shadow agreement, `sensor.powerplanner_plan` with every quarter (incl. the net-load band), the
blocks and the windows in its attributes, and `sensor.powerplanner_history` with what happened per
quarter since yesterday and the load-forecast error per part of the day.

Two dashboard views ([docs/dashboard.md](docs/dashboard.md), apexcharts-card 3.2 or newer from
HACS): an **overview** ([powerplanner-view.yaml](docs/powerplanner-view.yaml)) with the state, three
aligned charts from 12 h back to 24 h ahead, the coming charge/discharge blocks and the savings,
where pointing at a quarter explains it; and a **details** tab
([powerplanner-details-view.yaml](docs/powerplanner-details-view.yaml)) with the full plan and its
reasons, what happened today, savings per day, the load-forecast error and the diagnostic numbers.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/dashboard_dark.png">
  <img alt="Overview charts: prices with hatched discharge windows and solid planned discharge, battery power with net load, state of charge" src="docs/img/dashboard_light.png">
</picture>

The overview's charts with the two-peak example day at 12:10 (left of "now" executed, right of it
the plan). Solid is what the battery does (green discharge, orange charge from the grid, yellow
store solar), hatched is a window in which it covers the house load or stores surplus solar. In
the power chart the grey line is the household's net load: measured, the forecast the planner had
at the time (dotted) and, ahead, a band of a lower and a higher day (1 in 10).

## Controller response

| | Aggressive | Balanced | Smooth |
|---|---|---|---|
| Residual import kept | 10 W | 25 W | 50 W |
| Ignore changes smaller than | 20 W | 50 W | 100 W |
| Max change per step | 2500 W | 800 W | 300 W |
| Meter smoothing | none | medium | strong |
| Evaluates every | 2 s | 5 s | 15 s |

Smooth ignores short spikes (kettle, heat-pump start) at the cost of a little more grid
exchange. These are starting values, to be tuned once battery response times are measured.

## Status and safety

**Shadow by default.** Powerplanner reads, plans and explains and never writes to a device, so
it is safe next to any other energy management system.

**Active control** is an explicit choice on the device page and currently supports
Marstek Venus via the fonske Modbus TCP package:

- Refused, with the reason, while another controller is on or control entities are missing
  (one writer only).
- Every command is checked against the battery's register read-back and re-sent on mismatch.
- Back to shadow, integration unload or Home Assistant stop: the battery is set to stop at
  0 W and stays idle.
- Grid meter, battery power or SOC unavailable (after holding the last value 15 min): the
  battery idles, never guesses. `sensor.powerplanner_control` shows `no_data` with the reason,
  the plan gets a warning, and after 10 more minutes a Home Assistant notification appears that
  disappears once the data is back.
- Not yet verified: whether a running command expires on its own if Home Assistant crashes
  hard, and how fast the battery responds.

**Other batteries:** planning and shadow mode already work with any battery whose state of
charge and power are Home Assistant entities. Active control for other brands is planned as a
generic connector (a mode select plus charge and discharge power numbers), so most batteries
will only need an entity mapping. Requests welcome via the issue tracker.

## Install

HACS: open the three-dots menu, then *Custom repositories*. Add
`https://github.com/D0peX/powerplanner-ha` as type *Integration*, install *Powerplanner*,
restart Home Assistant, and add the integration under Settings > Devices & services.

The first screen asks what you want: **plan and control my battery**, or **no battery yet: how
many do I need?** (sizing, see [docs/sizing.md](docs/sizing.md)). One planner per Home Assistant;
a sizing entry can be added next to it, e.g. to see whether a second unit pays off.

Planning setup detects known connectors and fills in the entities:

- **Prices:** Tibber (`tibber.get_prices`, 15-minute, all-in), or any sensor with price-list
  attributes (e.g. Nord Pool).
- **Battery:** Marstek Venus via the Modbus TCP package (`marstek_m1`, `m2`, ...). Several
  units are planned as one battery, and in active mode the setpoint is shared in proportion
  to each unit's limit. Power limits are read from the battery's register read-back. Any
  other battery: pick its entities manually (planning and shadow mode).
- **Meter:** DSMR smart meter (power plus tariff 1/2 counters).
- **Solar:** Forecast.Solar (remaining today, tomorrow, peak times).
- **Tariff regime:** NL automatic (netting until 31 Dec 2026, market-price export from
  1 Jan 2027), NL without netting (to see the 2027 behaviour now), export equal to import, or
  export worth nothing. Supplier fee, energy tax 2026 and 2027, VAT and feed-in cost are
  editable.

## Development

```
python -m venv .venv && .venv/bin/pip install pytest                    # core tests
.venv/bin/python -m pytest
python3.14 -m venv .venv-ha && .venv-ha/bin/pip install pytest-homeassistant-custom-component pyyaml
.venv-ha/bin/python -m pytest                    # core + HA tests (+ dashboard JS if node is installed)
python -m tools.backtest QUARTERS.csv --scenario nl2027 --load forecast --execution follow
python -m tools.forecast_eval QUARTERS.csv --money       # load-forecast variants: accuracy and money
.venv-ha/bin/python -m tools.readme_charts                # example-day charts in docs/img
.venv-ha/bin/python -m tools.dashboard_screenshot --card-js apexcharts-card.js   # dashboard image
```

`custom_components/powerplanner/core/` is pure Python and never imports `homeassistant`. Design
notes and the full test catalogue are in `CLAUDE.md`.

License: MIT.
