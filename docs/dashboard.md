# Dashboard: see what the planner decided and why

**Complete view:** [powerplanner-view.yaml](powerplanner-view.yaml) is a full dashboard view
(sections layout): current state, a price chart that marks where the battery charges and
discharges, a battery power chart (with net load), a SOC chart, the plan in blocks, and the economics.
Needs [apexcharts-card](https://github.com/RomRider/apexcharts-card) from HACS.
Existing dashboard: *Edit dashboard* > *+* (add view) > three dots > *Edit in YAML*, paste the
file. New dashboard: create it, open the *Raw configuration editor* and put the file under
`views:` as a list item. The single cards below are the minimal version.

`sensor.powerplanner_plan` carries the whole plan in two attributes (not recorded):

- `quarters`: one row per quarter: `start`, `mode`, `power_w` (+ = discharge, - = charge),
  `soc_end_kwh`, `grid_kwh`, `price_ct` (import, all-in), `export_ct`, `net_load_kwh`
  (forecast, load minus PV), `value_ct` (what one stored kWh is worth after this quarter),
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
  battery).
- `segments`: runs with the same mode and reason, with `planned_kwh` and `actual_kwh`.

The view's charts join both: 12 h back to 24 h ahead, past left of "now", plan right of it.
In the battery chart one column series shows measured power in the past and planned power in
the future: green up = discharge, orange down = charge (`plotOptions.bar.colors.ranges`); the
dashed line is what the plan said at the time. SOC has its own chart (one y-axis per chart).
The export price line is hidden while it equals the import price (netting until 2027).

The three charts line up: the same `graph_span`/`span`, the same `xaxis.min/max` (set with
`EVAL:` to now -12 h / +24 h when the page loads, so the house icon returns there instead of to
all data), and one y-axis per chart with a fixed label width. Two apexcharts-card pitfalls,
found by rendering the view with the installed card in headless Chrome (30 Nov 2026):
- No `chart.group`: apexcharts pushes one chart's options (axes, colours) to every chart in the
  group, so all three showed the SOC axis in red and two stayed on "Loading...".
- The axis is a single `apex_config.yaxis` object, not the card's `yaxis:` list. The card copies
  that list once per series as hidden axes, and a `labels.minWidth` then reserves space once per
  series (6 x in the price chart), which shifted the plot areas apart.
Zoom and pan therefore work per chart. For a different window change `graph_span`,
`span.offset` and both `EVAL` expressions in all three charts. Quarters logged before v0.4.5 have no reason, export price, stored
value, SOC or grid power; those lines start where the new version started. Their window is
derived from the mode (DISCHARGE, ABSORB_PV).

How to read the chart: the battery discharges where the **price line** rises above the
**stored-value line** by more than wear, and charges where price / efficiency falls below it.
Where the two lines stay close, it does nothing: the gap does not pay for losses and wear.

## Chart (apexcharts-card, HACS)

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
  legend:
    show: true
  tooltip:
    shared: true
yaxis:
  - id: price
    decimals: 0
    apex_config:
      title: {text: ct/kWh}
  - id: power
    opposite: true
    decimals: 0
    apex_config:
      title: {text: W (+ discharge / - charge)}
  - id: soc
    opposite: true
    min: 0
    max: 100
    decimals: 0
    apex_config:
      title: {text: SOC %}
series:
  - entity: sensor.powerplanner_plan
    name: Import price
    yaxis_id: price
    type: line
    curve: stepline
    stroke_width: 2
    data_generator: |
      return (entity.attributes.quarters || []).map(q => [new Date(q.start).getTime(), q.price_ct]);
  - entity: sensor.powerplanner_plan
    name: Value of a stored kWh
    yaxis_id: price
    type: line
    curve: stepline
    stroke_width: 1
    stroke_dash: 4
    data_generator: |
      return (entity.attributes.quarters || []).map(q => [new Date(q.start).getTime(), q.value_ct]);
  - entity: sensor.powerplanner_plan
    name: Battery power
    yaxis_id: power
    type: column
    data_generator: |
      return (entity.attributes.quarters || []).map(q => [new Date(q.start).getTime(), q.power_w]);
  - entity: sensor.powerplanner_plan
    name: SOC (expected)
    yaxis_id: soc
    type: line
    curve: smooth
    stroke_width: 2
    data_generator: |
      const cap = (entity.attributes.battery || {}).capacity_kwh || 1;
      return (entity.attributes.quarters || []).map(q =>
        [new Date(q.start).getTime() + 15 * 60 * 1000, Math.round(q.soc_end_kwh / cap * 1000) / 10]);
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
  | {{ as_timestamp(g.start) | timestamp_custom('%a %H:%M') }}-{{ as_timestamp(g.end) | timestamp_custom('%H:%M') }} | {{ g.mode }} | {{ g.min_price_ct }}-{{ g.max_price_ct }} | {{ '%+.2f' | format(g.battery_kwh) }} kWh | {{ g.explanation }} |
  {%- endfor %}

  Expected saving over the horizon: EUR {{ states('sensor.powerplanner_expected_savings') }}
  (incl. wear) · horizon until {{ as_timestamp(states('sensor.powerplanner_horizon_end')) | timestamp_custom('%a %H:%M') }}
```

The explanation of a block is that of its first quarter.

## When does the planner evaluate?

- **Every quarter**, 5 s after :00, :15, :30 and :45, it re-plans the whole horizon from the
  current SOC. Also at start-up and after a settings change.
- **Prices** are fetched at most once an hour, and from 15:00 every 10 minutes until
  tomorrow's prices are in.
- **Load profile** (7-day median from the recorder statistics) is refreshed every 6 hours.
- **Load follower** (`sensor.powerplanner_setpoint`): on every grid-meter or battery-power
  update, at most every 5 s, it computes the battery setpoint for this quarter. In a discharge
  window it covers the household load up to the power limit and never exports; in a PV window
  (or when unforecast PV surplus is worth storing) it charges from surplus only, never from the
  grid. Shadow mode: computed and shown, never sent to the battery.
- No `replan_threshold` yet: a new plan replaces the old one every quarter, even if it is only
  marginally different (known gap).


## Savings

`sensor.powerplanner_savings_today` and `sensor.powerplanner_savings_total` (EUR, incl. wear) come
from the meter registers and battery counters per quarter (`core/savings.py`):
saving = cost without battery - cost with battery - wear. The total has `state_class: total`, so
HA's statistics show it per day, month or year (the view's "Savings" section uses a
statistics-graph with `stat_types: [change]`, `period: day`). The `days` attribute of the total
(last 31 days) feeds the day table: without/with battery, wear, saving, charged and discharged kWh
with average prices, and "of best possible", the day replayed with hindsight by the same planner.
Quarters without meter or battery data are listed as missing, never counted as zero. History
before this version is only available for the days still in the 7-day quarter log.
