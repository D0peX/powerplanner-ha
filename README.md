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

## What it is worth (backtest, example household)

Netherlands, Tibber, 4 kWp PV, heat pump, 5.12 kWh battery, Jan-Oct 2026 hourly data,
wear 4 ct, minimum margin 3 ct:

| Scenario | Without battery | With Powerplanner (incl. wear) | Gain |
|---|---|---|---|
| 2026 rules (netting) | EUR 1038 | EUR 954 | EUR 84 (price shifting only) |
| 2027 rules (no netting) | EUR 1271 | EUR 1046 | EUR 191-224 |

The end of netting costs this household about EUR 232 over these 10 months. With the battery,
the 2027 bill is almost back at the 2026 level. Caveats: 2026 prices used for 2027, perfect
load foresight, and the 2027 energy tax is not yet known.

## Transparency: what it publishes

| Entity | Meaning |
|---|---|
| `sensor.powerplanner_mode` | Strategy for this quarter: IDLE, SELF_CONSUME, ABSORB_PV, CHARGE_GRID, DISCHARGE |
| `sensor.powerplanner_planned_power` | Planned battery AC power (W, + = discharge) |
| `sensor.powerplanner_reason` / `_explanation` | Stable reason code plus a sentence |
| `sensor.powerplanner_margin_now` | Best round-trip margin through this quarter after losses and wear |
| `sensor.powerplanner_stored_value` | What one more stored kWh is worth from now on (this drives decisions) |
| `sensor.powerplanner_stored_cost` | What the energy in the battery cost (shown for information; decisions do not use it) |
| `sensor.powerplanner_expected_savings` | Plan vs. the same horizon without a battery |
| `sensor.powerplanner_plan` | Every planned quarter, in the attributes |
| `sensor.powerplanner_shadow_agreement` | How often the battery's actual direction matched the plan |

A complete dashboard view (charts, plan in blocks, economics) to paste into any dashboard is in
[docs/powerplanner-view.yaml](docs/powerplanner-view.yaml); see [docs/dashboard.md](docs/dashboard.md). The planner re-plans every quarter.

## Status

**Shadow by default.** Powerplanner reads, plans and explains, and never writes to a device, so
it is safe next to any other energy management system. **Active control** (v0.4, Marstek Venus
via the fonske Modbus package) is an explicit switch on the device page
(`select.powerplanner_operating_mode`). It is refused while another controller is on, every
command is checked against the battery's register read-back, and on shutdown the battery is
left idle. One controller follows the grid meter (never exporting battery energy); the
battery connector only turns watts into device writes. Controller response: aggressive,
balanced or smooth.

## Install

HACS: open the three-dots menu, then *Custom repositories*. Add
`https://github.com/D0peX/powerplanner-ha` as type *Integration*, install *Powerplanner*,
restart Home Assistant, and add the integration under Settings > Devices & services.

Setup detects known connectors and fills in the entities:

- **Prices:** Tibber (`tibber.get_prices`, 15-minute, all-in), or any sensor with price-list
  attributes (e.g. Nord Pool).
- **Battery:** Marstek Venus via the Modbus TCP package (`marstek_m1`, `m2`, ...). Several
  units are planned as one battery. Any other battery: pick its entities manually.
- **Meter:** DSMR smart meter (power plus tariff 1/2 counters).
- **Solar:** Forecast.Solar (remaining today, tomorrow, peak times).
- **Tariff regime:** NL automatic (netting until 31 Dec 2026, market-price export from
  1 Jan 2027), NL without netting (to see the 2027 behaviour now), export equal to import, or
  export worth nothing. Supplier fee, energy tax, VAT and feed-in cost are editable.

## Development

```
python -m venv .venv && .venv/bin/pip install pytest                    # core tests
.venv/bin/python -m pytest
python3.14 -m venv .venv-ha && .venv-ha/bin/pip install pytest-homeassistant-custom-component
.venv-ha/bin/python -m pytest                                             # core + HA tests
```

`custom_components/powerplanner/core/` is pure Python and never imports `homeassistant`. Design
notes and the full test catalogue are in `CLAUDE.md`.

License: MIT.
