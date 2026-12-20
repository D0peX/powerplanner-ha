# Battery sizing: how many units pay off, before you buy one

Add Powerplanner a second time (or for the first time) and choose **"No battery yet: how many do
I need?"**. No battery, controller or P1 reader is required: the sizing replays your own hourly
history through the same planner and load follower that drive a real battery
(`core/simulate.py`, `core/sizing.py`), for 1 up to N units of the battery you enter, under the
2026 rules (netting) and the 2027 rules (no netting, export at market price).

## History sources

| Source | What it needs | How far back |
|---|---|---|
| **Tibber statistics** | The Tibber integration. It imports hourly consumption, cost, feed-in and feed-in credit (`tibber:energy_consumption_<home>`, `_totalcost_`, `_production_`, `_profit_`) into the long-term statistics, up to 5 years back on first set-up. Price per hour = cost / consumption; in sunny hours without consumption = profit / production, which on the reference install was the import price minus the sales fee (2.48 ct incl. VAT in 2026), so those hours are priced slightly low. | From your Tibber contract start (or 5 years). |
| **Meter statistics** | Grid import and export counters (P1/DSMR `total_increasing` sensors) plus an **all-in** import price sensor that has long-term statistics (`state_class: measurement`; its hourly mean is used). | As long as both have existed in HA. Raw states are purged after 10 days; the hourly statistics stay. |

Other price history providers can be added as a source later. Candidates found in Home Assistant
core, not yet verified for depth: EnergyZero (`energyzero.get_energy_prices`) and EasyEnergy
(`easyenergy.get_energy_usage_prices`) accept any start date; to check how far back they go,
call the action in *Developer tools > Actions* with a date a year ago. Their prices are market
prices plus that supplier's own fee, so the tariff profile must be applied.

Checked on the reference install (Dec 2026): Tibber statistics from Sep 2025; cost / consumption
was 0.3-1.7 ct (about 1 %) below the price sensor's hourly mean on the hours compared
(consumption-weighted within the hour; the rest is unverified).

## What you enter

One unit as sold: price, capacity, charge and discharge power, warranty cycles, depth of
discharge, **calendar life in years**, round-trip efficiency (0.87 measured on a Marstek Venus E
3.0, AC to AC) and standby loss (7 W measured on the same). Plus the number of units to compare
(each count takes minutes) and the tariff knobs (energy tax 2026/2027, supplier fee, VAT, VAT on
export, feed-in cost).

## What you get

`sensor.powerplanner_sizing`: the number of units with the best lifetime result under the 2027
rules (0 = none pays off). Attributes per rule set and unit count:

| Attribute | Meaning |
|---|---|
| `cash_per_year_eur` | Lower energy bill per year (before wear), extrapolated from the covered days. |
| `extra_vs_one_less_eur` | What this unit adds over one unit less: **the answer to "how many"**. |
| `saving_incl_wear_per_year_eur` | Cash minus wear (purchase price spread over the warranty cycles). |
| `cycles_per_year`, `life_years` | Life = the calendar years or the warranty cycles, whichever ends first. |
| `payback_years`, `lifetime_net_eur` | Purchase price / cash per year; cash x life - purchase price. |

`coverage` lists the covered days and the months with at least 80 % of their hours. A history of
only winter months says little about summer PV; the result is extrapolated, not seasonally
corrected. `button.powerplanner_sizing_run` recomputes; it also runs weekly and at start-up when
the last result is older than a week.

## Limits (read before trusting the number)

- Past prices stand in for future ones. The 2027 rule set re-prices the history: the market price is
  recovered from the all-in price with the 2026 components and priced with the 2027 rules. Data from
  before 2026 is recovered with the 2026 energy tax (a small error).
- Hourly data: import and export within the same hour are netted, and the price is the hour's
  average. Fast PV/load swings within an hour are invisible, so the PV value is understated for
  some households and the arbitrage slightly overstated (quarter prices vary more).
- The load forecast is a 7-day median of net load without a PV forecast (the live planner uses a
  PV-aware 14-day profile, which needs a logged PV forecast that history does not have); executed
  against the real load (follow), like the real controller.
- Efficiency per power level, battery ageing, a grid connection limit and flex loads are not
  modelled.

## Dashboard card

```yaml
type: markdown
title: Battery sizing
content: |
  {% set s = 'sensor.powerplanner_sizing' %}
  {% set a = states[s].attributes if states[s] is defined else {} %}
  {% if a.status == 'running' %}Computing: {{ a.progress }}…{% elif a.error %}⚠️ {{ a.error }}{% endif %}
  {% set c = a.coverage or {} %}
  History: {{ c.days }} days, full months {{ (c.months_covered or []) | join(', ') }}.
  Wear {{ a.wear_ct_per_kwh }} ct/kWh. Recommended (2027 rules): **{{ states(s) }} unit(s)**.
  {% for sc, rows in (a.scenarios or {}).items() %}

  **{{ sc }} rules**

  | Units | kWh | Saving/yr | Extra unit adds | Cycles/yr | Life | Payback | Net over life |
  |---|---|---|---|---|---|---|---|
  {%- for r in rows %}
  | {{ r.units }} | {{ r.capacity_kwh }} | € {{ r.cash_per_year_eur | round(0) | int }} | € {{ r.extra_vs_one_less_eur | round(0) | int }} | {{ r.cycles_per_year }} | {{ r.life_years }} y | {{ (r.payback_years ~ ' y') if r.payback_years else 'never' }} | € {{ r.lifetime_net_eur }} |
  {%- endfor %}
  {% endfor %}
```
