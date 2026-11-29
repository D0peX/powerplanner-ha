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

The planner looks ahead over all known prices (today, plus tomorrow from 15:00). It accounts
for the household's load, the solar forecast and the battery's power limits. It holds energy
for a later, more expensive peak instead of spending it at the first quarter that looks good.

## How it runs: plan, windows, follow the meter

1. **Plan** (every quarter): a dynamic program decides how much energy should move in each
   quarter, using prices, a load forecast (7-day median per hour) and the solar forecast.
2. **Windows**: the plan becomes discharge and solar windows. A window holds the planned
   quarters plus neighbours whose price is within a tolerance (default 1 ct), and an energy
   budget: the battery level the plan wants to keep afterwards.
3. **Follow the meter** (every few seconds): inside a window one controller covers the
   household's load from the grid meter up to the power limit, and never pushes battery energy
   to the grid. In a solar window it charges from surplus only, never from the grid. Outside
   windows it stores unforecast solar surplus when that is worth more than exporting it.

Why not just send the planned power per quarter? The forecast is never exact. A fixed power
exports whenever the real load is lower, and on a plateau of similar prices the plan scatters
single quarters. Following the meter inside a window avoids both.

## What it is worth (backtest, example household)

Netherlands, Tibber, 4 kWp PV, heat pump, 5.12 kWh battery, Jan-Oct 2026 hourly data,
wear 4 ct, minimum margin 3 ct, efficiency 85 %. Gain versus the same household without a
battery, including wear:

| Rules | Plan executed as fixed power | Windows + follow the meter | Perfect load foresight (upper bound) |
|---|---|---|---|
| 2026 (netting) | EUR 89 | EUR 91 | EUR 84 (earlier run at 83 % efficiency) |
| 2027 (no netting) | EUR 137 | **EUR 180** | EUR 199 |

- From 2027 the battery mainly stores solar: an exported kWh earns about 3 ct, a stored one
  avoids about 23 ct. Without a battery, the end of netting costs this household about
  EUR 180 over these 10 months (EUR 1038 -> 1217).
- With fixed power per quarter, 87 kWh of battery energy would have gone to the grid. Following
  the meter: none.
- The remaining gap to perfect foresight (about EUR 20) is forecast quality.
- 2027 rules as Tibber describes them: export earns the quarter market price (plus VAT on the
  net invoice), no energy tax, no fees, no feed-in costs. Energy tax 2027: 8.80 ct excl. VAT,
  the provisional rate (final in December 2026; editable).
- Caveats: 2026 market prices stand in for 2027. Hourly data hides what happens within a
  quarter.

## What you see in Home Assistant

The device page separates what happens from what you can set.

**Sensors**

| Entity | Meaning |
|---|---|
| `sensor.powerplanner_mode` | Strategy now: IDLE, SELF_CONSUME, ABSORB_PV, CHARGE_GRID, DISCHARGE |
| `sensor.powerplanner_setpoint` | What the battery is (or in shadow mode would be) told now, in W (+ = discharge) |
| `sensor.powerplanner_control` | shadow, active, refused (with the reason) or mismatch (the battery did not confirm) |
| `sensor.powerplanner_planned_power` | Power the plan has for this quarter |
| `sensor.powerplanner_reason` / `_explanation` | Stable reason code plus a sentence |
| `sensor.powerplanner_stored_value` | What one more stored kWh is worth from now on (this drives decisions) |
| `sensor.powerplanner_expected_savings` | Plan vs. the same horizon without a battery |

**Configuration** (change live, no restart)

| Entity | Meaning |
|---|---|
| `select.powerplanner_operating_mode` | `shadow` (default: plan and explain only) or `active` (control the battery) |
| `select.powerplanner_controller_response` | `aggressive`, `balanced` or `smooth`: how fast the controller follows the meter |
| `number.powerplanner_min_margin_ct` | Minimum gain per kWh after losses and wear (default 3 ct) |
| `number.powerplanner_window_tol_ct` | Price tolerance that widens a window (default 1 ct) |
| `number.powerplanner_wear_ct`, `_eta_rt` | Battery wear per discharged kWh, round-trip efficiency |

**Diagnostic**: margin now, stored cost (what the energy in the battery cost; shown, never
used for decisions), terminal value, efficiency, horizon end, solar forecast, shadow agreement,
and `sensor.powerplanner_plan` with every quarter, the blocks and the windows in its attributes.

A complete dashboard view (price chart with windows, battery chart, plan in blocks, controls)
is in [docs/powerplanner-view.yaml](docs/powerplanner-view.yaml); paste it into any dashboard
(see [docs/dashboard.md](docs/dashboard.md)). It needs apexcharts-card from HACS.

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

**Active control** (v0.4) is an explicit choice on the device page and currently supports
Marstek Venus via the fonske Modbus TCP package:

- Refused, with the reason, while another controller is on or control entities are missing
  (one writer only).
- Every command is checked against the battery's register read-back and re-sent on mismatch.
- Back to shadow, integration unload or Home Assistant stop: the battery is set to stop at
  0 W and stays idle.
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

Setup detects known connectors and fills in the entities:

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
```

`custom_components/powerplanner/core/` is pure Python and never imports `homeassistant`. Design
notes and the full test catalogue are in `CLAUDE.md`.

License: MIT.
