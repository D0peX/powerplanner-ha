# Dashboard: see what the planner decided and why

**Two views** (sections layout, need [apexcharts-card](https://github.com/RomRider/apexcharts-card)
**3.2 or newer** from HACS for the charts: `[[[ ]]]` code and the `rangeArea` band):

- [powerplanner-view.yaml](powerplanner-view.yaml), the **overview**: current state and controls,
  three aligned charts (prices with the charge/discharge windows, battery power with net load,
  SOC), "Coming up" (only the charge and discharge blocks, one line each; when nothing is
  planned it says why) and the savings (today, total, plan, a bar per day).
  **Point at or tap a quarter** in the price or battery chart: the tooltip says what was planned
  or measured there and why (the planner's sentence for that quarter, or for the past the
  reason code in words).
- [powerplanner-details-view.yaml](powerplanner-details-view.yaml), the **details**: the plan in
  blocks with every explanation, what happened today (planned vs measured), savings per day with
  "of best possible", and the diagnostic numbers.

Add each as a view: *Edit dashboard* > *+* (add view) > three dots > *Edit in YAML*, paste the
file; they show as two tabs. New dashboard: open the *Raw configuration editor* and put both
under `views:` as list items. The single cards below are the minimal version.

The tooltip is `[[[ ]]]` code in `apex_config.tooltip.custom` that returns a function (apexcharts-card
v3; `EVAL:` is deprecated there). At hover time it reads the plan and history from
`document.querySelector('home-assistant').hass`, the Home Assistant frontend's own object, and falls
back to the `hass` the card passes in; it matches the hovered time to its quarter. A custom tooltip
keeps apexcharts' own tooltip box (v3's new tooltip is not used); the content sets its own background.
Checked in headless Chrome with apexcharts-card 3.2.0 (20 Dec 2026).

`sensor.powerplanner_plan` carries the whole plan in two attributes (not recorded):

- `quarters`: one row per quarter: `start`, `mode`, `power_w` (+ = discharge, - = charge),
  `soc_end_kwh`, `grid_kwh`, `price_ct` (import, all-in), `export_ct`, `net_load_kwh`
  (forecast, load minus PV), `net_load_p10_kwh` / `net_load_p90_kwh` (band: low and high load
  hour of the same 7-day window, minus PV P50 resp. PV P90; shown only, the planner plans on the
  middle value), `value_ct` (what one stored kWh is worth after this quarter),
  `reason`, `margin_ct`.
- `segments`: consecutive quarters with the same mode and reason merged into blocks: `start`,
  `end`, `mode`, `reason`, `explanation`, `quarters`, `battery_kwh` (+ = discharged),
  `avg/min/max_price_ct`, `soc_start_kwh`, `soc_end_kwh`.

`sensor.powerplanner_history` carries what happened, per quarter since yesterday 00:00 local
(not recorded; the integration keeps 7 days in its own storage, so it survives restarts):

- `quarters`: `start`, `mode`, `reason`, `window` (discharge/absorb/none), `power_w` (what the
  DP planned at the time), `dispatch_w` (the instruction given), `price_ct`, `export_ct`,
  `value_ct`, `soc_kwh` (at quarter start), `battery_w` (measured average AC power from the
  battery's lifetime counters, + = discharge; empty while the quarter runs), `grid_w`
  (measured average grid power from the meter, + = import), `load_w` (net load = grid +
  battery, from the meter registers when known), `forecast_load_w` (the net load the planner
  assumed for that quarter when it started; empty for quarters logged before v0.5.5).
- `segments`: runs with the same mode and reason, with `planned_kwh` and `actual_kwh`.
- `forecast_error`: forecast vs measured net load over the whole 7-day log, overall and per part
  of the local day (`bias_kwh_h`, + = forecast too high; `mae_kwh_h`; `quarters`). The details view
  shows it as a table; the battery chart shows `forecast_load_w` as a dotted line next to the
  measured net load.

The overview's charts join both: 12 h back to 24 h ahead, past left of "now", plan right of it.
In the price chart, **solid** areas are what the battery does (planned in the future, measured in
the past): green discharge, yellow store solar, orange charge from the grid. **Hatched** areas are
windows: the battery covers the house load (green) or stores surplus solar (yellow) there, within
the energy the plan has for the window, so a quarter can be hatched while the plan for that single
quarter is idle. The hatching is `apex_config.fill.type` (a list by series position; a test checks
it matches the series).

In the battery chart one stepped area shows measured power in the past and planned power in
the future: green up = discharge, orange down = charge (`color_threshold`). It is an area, not
columns: apexcharts pads a time axis for columns, which shifted this chart a few pixels against the
other two (found 23 Dec 2026). The dashed line is what the plan said at the time, the grey line the
net load (dotted: the forecast at the time; band ahead: a lower and a higher day, 1 in 10). SOC has
its own chart (one y-axis per chart). The export price line is hidden while it equals the import
price (netting until 2027).

The README image (`docs/img/dashboard_*.png`) is made by `tools/dashboard_screenshot.py`: it runs an
example day through the planner, builds the plan and history states at a chosen time and renders
this view's charts with apexcharts-card in headless Chrome (bundle from your own Home Assistant).

The three charts line up: the same `graph_span`/`span`, the same `xaxis.min/max` (set with
`[[[ return Date.now() ... ]]]` to now -12 h / +24 h when the page loads, so the house icon returns there instead of to
all data), and one y-axis per chart with a fixed label width. Two apexcharts-card pitfalls,
found by rendering the view with the installed card in headless Chrome (30 Nov 2026):
- No `chart.group`: apexcharts pushes one chart's options (axes, colours) to every chart in the
  group, so all three showed the SOC axis in red and two stayed on "Loading...".
- The axis is a single `apex_config.yaxis` object, not the card's `yaxis:` list. The card copies
  that list once per series as hidden axes, and a `labels.minWidth` then reserves space once per
  series (6 x in the price chart), which shifted the plot areas apart.
Zoom and pan therefore work per chart. apexcharts-card v3 has a card-level `sync: {group: ...}`
(shared hover time and zoom); it did not show a shared crosshair or zoom in headless Chrome and gave
the SOC chart a stray reset button, so the view does not use it (try it live if you like). v3's modern
layout fades areas towards the bottom; the window areas set `fade: false`. For a different window
change `graph_span`, `span.offset` and both `[[[ ]]]` expressions in all three charts. Quarters logged before v0.4.5 have no reason, export price, stored
value, SOC or grid power; those lines start where the new version started. Their window is
derived from the mode (DISCHARGE, ABSORB_PV).

How to read the chart: the battery discharges where the **price line** rises above the
**stored-value line** by more than wear, and charges where price / efficiency falls below it.
Where the two lines stay close, it does nothing: the gap does not pay for losses and wear.

## Chart (apexcharts-card, HACS), minimal

Prices and the value of a stored kWh for the plan horizon, one y-axis. For battery power and
SOC use separate charts (see the full view): one axis per chart keeps them aligned and readable.
Set the axis in `apex_config.yaxis` (an object), not in the card's `yaxis:` list (see above).

```yaml
type: custom:apexcharts-card
header:
  show: true
  title: Powerplanner plan
graph_span: 2d
span:
  start: day
now:
  show: true
  label: now
apex_config:
  legend: {show: true}
  tooltip: {shared: true}
  yaxis: {title: {text: ct/kWh}, decimalsInFloat: 0}
series:
  - entity: sensor.powerplanner_plan
    name: Import price
    type: line
    curve: stepline
    stroke_width: 2
    data_generator: |
      return (entity.attributes.quarters || []).map(q => [new Date(q.start).getTime(), q.price_ct]);
  - entity: sensor.powerplanner_plan
    name: Value of a stored kWh
    type: line
    curve: stepline
    stroke_width: 1
    stroke_dash: 4
    data_generator: |
      return (entity.attributes.quarters || []).map(q => [new Date(q.start).getTime(), q.value_ct]);
```

## Plan as text (Markdown card, built in)

```yaml
type: markdown
title: Plan in blocks
content: |
  **Now:** {{ states('sensor.powerplanner_mode') }}, {{ states('sensor.powerplanner_explanation') }}

  | When | What | Price ct | Battery | Why |
  |---|---|---|---|---|
  {%- for g in state_attr('sensor.powerplanner_plan', 'segments') or [] %}
  | {{ as_timestamp(g.start) | timestamp_custom('%a %H:%M') }}-{{ as_timestamp(g.end) | timestamp_custom('%H:%M') }} | {{ g.mode }} | {{ g.min_price_ct }}-{{ g.max_price_ct }} | {{ ('discharge %.2f kWh' | format(g.battery_kwh) if g.battery_kwh > 0 else 'charge %.2f kWh' | format(-g.battery_kwh)) if g.battery_kwh | abs >= 0.005 else '-' }} | {{ g.explanation }} |
  {%- endfor %}

  Expected saving over the horizon: EUR {{ states('sensor.powerplanner_expected_savings') }}
  (incl. wear) · horizon until {{ as_timestamp(states('sensor.powerplanner_horizon_end')) | timestamp_custom('%a %H:%M') }}
```

The explanation of a block is that of its first quarter.

## When does the planner evaluate?

- **Every quarter**, 5 s after :00, :15, :30 and :45, it re-plans the whole horizon from the
  current SOC. Also at start-up and after a settings change.
- **Prices** are fetched at most once an hour, and from 13:00 every quarter until tomorrow's
  prices are in (EPEX publishes ~12:45; Tibber had them at 13:15-14:30 in Dec 2026).
- **Load profile** is refreshed every 6 hours: a 14-day trimmed mean per local hour of the estimated
  load, i.e. net load from the recorder statistics plus the PV forecast logged for those hours (the
  history already contains PV; adding it back means the plan subtracts the PV forecast only once).
  Hours from before v0.5.5 have no logged PV forecast and count as PV 0.
- **Load follower** (`sensor.powerplanner_setpoint`): on every grid-meter or battery-power
  update, at most every 5 s, it computes the battery setpoint for this quarter. In a discharge
  window it covers the household load up to the power limit and never exports; in a PV window
  (or when unforecast PV surplus is worth storing) it charges from surplus only, never from the
  grid. Shadow mode: computed and shown, never sent to the battery. Without the grid meter,
  battery power or SOC it gives 0 W and `sensor.powerplanner_control` shows `no_data`.
- **Savings** are booked at every quarter boundary (meter registers and battery counters);
  yesterday's hindsight comparison is computed once the day is complete.
- No `replan_threshold` yet: a new plan replaces the old one every quarter, even if it is only
  marginally different (known gap).


## Savings

`sensor.powerplanner_savings_today` and `sensor.powerplanner_savings_total` (EUR, incl. wear) come
from the meter registers and battery counters per quarter (`core/savings.py`):
saving = cost without battery - cost with battery - wear, with energy bought for later booked on
the day it is used: charging adds its cost to a stock, and every stored kWh that leaves the battery
(discharge, conversion and standby losses) is charged at the stock's average cost (`Inventory`,
followed on the measured SOC). `cash_saving_eur` per day keeps the plain cash view. Over a long period
both are equal except for the cost of what is still stored. The total has `state_class: total`, so
HA's statistics show it per day, month or year (the view's "Savings" section uses a
statistics-graph with `stat_types: [change]`, `period: day`). The `days` attribute of the total
(last 31 days) feeds the day table: without/with battery, wear, saving, charged and discharged kWh
with average prices, and "of best possible", the day replayed with hindsight by the same planner.
Quarters without meter or battery data are listed as missing, never counted as zero. History
before this version is only available for the days still in the 7-day quarter log.
