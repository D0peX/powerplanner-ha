# Powerplanner for Home Assistant

A price-driven home battery planner that decides, per 15-minute price interval, what the
battery should do, and says why. Connector-agnostic: it reads ordinary HA entities (prices,
smart meter, battery state, solar forecast).

**Status: v0.1, shadow mode only.** Powerplanner reads, plans and explains. It never writes to
a device, so it is safe to run next to any other energy management system.

## What it publishes

| Entity | Meaning |
|---|---|
| `sensor.powerplanner_mode` | Strategy for the current quarter: IDLE, SELF_CONSUME, ABSORB_PV, CHARGE_GRID, DISCHARGE |
| `sensor.powerplanner_planned_power` | Planned battery AC power (W, + = discharge) |
| `sensor.powerplanner_reason` / `_explanation` | Stable reason code and a readable sentence, e.g. `IDLE_MARGIN_TOO_LOW` |
| `sensor.powerplanner_margin_now` | Best round-trip margin through this quarter after losses and wear (ct/kWh) |
| `sensor.powerplanner_stored_value` | What one more stored kWh is worth from now on (drives decisions) |
| `sensor.powerplanner_stored_cost` | What the energy in the battery cost (explanation only, sunk cost) |
| `sensor.powerplanner_plan` | Full quarter array in attributes (not recorded) |
| `sensor.powerplanner_expected_savings` | Plan vs. the same horizon without a battery |
| `sensor.powerplanner_shadow_agreement` | How often the battery's actual direction matched the plan |

## Economics in one line

```
margin = discharge price - charge price / round-trip efficiency - wear
act only if margin > min_margin
```

All knobs (efficiency, wear or purchase price + warranty cycles, minimum margin) are set in the
config flow and visible on the sensors.

## Install

HACS: HACS > three dots > Custom repositories > `https://github.com/D0peX/powerplanner-ha`,
type *Integration*. Install *Powerplanner*, restart Home Assistant, then add the integration
under Settings > Devices & services.

Manual: copy `custom_components/powerplanner` to `/config/custom_components/powerplanner`, restart
Home Assistant, then add the integration under Settings > Devices & services.

Price sources: the Tibber action `tibber.get_prices`, or any sensor with price-list attributes
(e.g. Nord Pool `raw_today` / `raw_tomorrow`, all-in or market price plus the NL tariff profile).

## Development

```
python -m venv .venv && .venv/bin/pip install pytest           # core tests, Python >= 3.9
.venv/bin/python -m pytest
python3.14 -m venv .venv-ha && .venv-ha/bin/pip install pytest-homeassistant-custom-component
.venv-ha/bin/python -m pytest                                    # core + HA tests
```

`custom_components/powerplanner/core/` is pure Python and never imports `homeassistant`.
Design notes and the test catalogue: `CLAUDE.md`.

License: MIT.
