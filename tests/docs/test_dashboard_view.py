"""The dashboard view parses, and every apexcharts data_generator runs on a plan (needs node)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")
VIEW = Path(__file__).resolve().parents[2] / "docs" / "powerplanner-view.yaml"
def _node() -> str | None:
    """A node binary that actually runs here (an x86 build on Apple Silicon does not)."""
    for cand in ("/opt/homebrew/bin/node", shutil.which("node")):
        if cand and Path(cand).exists():
            try:
                subprocess.run([cand, "--version"], capture_output=True, timeout=10, check=True)
                return cand
            except (OSError, subprocess.SubprocessError):
                continue
    return None


NODE = _node()
BATTERY = "Battery: discharge (green) / charge (orange)"


def _plan_state() -> dict:
    t0 = 1795960800000  # ms, a quarter boundary
    quarters = []
    for i in range(8):
        start = t0 + i * 900000
        iso = __import__("datetime").datetime.fromtimestamp(start / 1000, __import__("datetime").timezone.utc).isoformat()
        quarters.append({"start": iso, "mode": "CHARGE_GRID" if i == 0 else ("DISCHARGE" if i in (4, 6) else "IDLE"),
                         "power_w": -1500 if i == 0 else (1000 if i in (4, 6) else 0), "soc_end_kwh": 2.0,
                         "price_ct": 30.0 + i, "export_ct": 3.0, "net_load_kwh": 0.4, "value_ct": 33.0})
    windows = [{"kind": "discharge", "start": quarters[3]["start"], "end": quarters[7]["start"],
                "limit_kwh": 1.0, "threshold_ct": 32.0, "planned_kwh": 0.5}]
    return {"entity_id": "sensor.powerplanner_plan", "state": "8",
            "attributes": {"quarters": quarters, "windows": windows,
                           "battery": {"capacity_kwh": 5.12, "max_discharge_w": 1000}}}


def _history_state() -> dict:
    """Four past quarters before the plan, plus one overlapping the plan's first quarter."""
    t0 = 1795960800000 - 4 * 900000
    dt = __import__("datetime")
    rows = []
    for i in range(5):
        iso = dt.datetime.fromtimestamp((t0 + i * 900000) / 1000, dt.timezone.utc).isoformat()
        rows.append({"start": iso, "mode": "DISCHARGE" if i in (1, 2) else "IDLE", "reason": "X",
                     "window": "discharge" if i in (1, 2) else None, "power_w": 900 if i in (1, 2) else 0,
                     "price_ct": 40.0 + i, "export_ct": 40.0, "value_ct": 35.0, "soc_kwh": 2.0,
                     "battery_w": 1000 if i in (1, 2) else 0, "grid_w": 500, "load_w": 1500})
    return {"entity_id": "sensor.powerplanner_history", "state": "5", "attributes": {"quarters": rows}}


def _series():
    view = yaml.safe_load(VIEW.read_text())
    for sec in view["sections"]:
        for card in sec["cards"]:
            if card["type"].startswith("custom:apexcharts"):
                yield from card["series"]


def test_view_parses_and_uses_only_powerplanner_entities():
    view = yaml.safe_load(VIEW.read_text())
    text = VIEW.read_text()
    assert view["type"] == "sections"
    for word in text.split():
        if word.startswith(("sensor.", "select.", "number.")) and "marstek" in word:
            pytest.fail(f"view must not depend on a battery brand: {word}")


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_chart_generators_run(tmp_path):
    js = ("const entity=" + json.dumps(_plan_state()) + ";\nconst hass={states:{'sensor.powerplanner_history':"
          + json.dumps(_history_state()) + "}};\nconst out={};\n")
    names = []
    for s in _series():
        names.append(s["name"])
        js += "out[%s]=(function(){%s})();\n" % (json.dumps(s["name"]), s["data_generator"])
    js += "console.log(JSON.stringify(out));\n"
    f = tmp_path / "gen.js"
    f.write_text(js)
    res = subprocess.run([NODE, str(f)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert set(out) == set(names)
    for name, pts in out.items():
        assert all(len(p) == 2 for p in pts), name
    win = [p for p in out["Discharge window (hatched)"] if p[1] is not None]
    assert len(win) == 12  # 2 past + 4 planned quarters in a window, 2 points each (stepped fill)
    assert [p for p in out["Grid charge"] if p[1] is not None][0][1] == 30.0
    # Solid = what the battery does (planned in the future, measured in the past), hatched = window.
    done = [p for p in out["Discharge (planned / done)"] if p[1] is not None]
    assert len(done) == 8  # 2 past measured + 2 planned quarters, 2 points each
    # Past and plan join without overlap: 4 history quarters (the 5th is the plan's first) + 8,
    # plus a closing point so the last quarter's step is drawn.
    price = out["Import price"]
    assert len(price) == 13 and price[-1][0] - price[-2][0] == 900000 and [p[1] for p in price[:5]] == [40.0, 41.0, 42.0, 43.0, 30.0]
    assert [t for t, _ in price] == sorted(t for t, _ in price)
    battery = out[BATTERY]
    assert [p[1] for p in battery[:5]] == [0, 1000, 1000, 0, -1500] and len(battery) == 13  # + closing point of the stepped area
    assert out["Export price"] != []  # export differs from import in the fixture


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_chart_generators_run_without_history(tmp_path):
    """Fresh install: no history entity yet, the charts still show the plan."""
    js = "const entity=" + json.dumps(_plan_state()) + ";\nconst hass={states:{}};\nconst out={};\n"
    for s in _series():
        js += "out[%s]=(function(){%s})();\n" % (json.dumps(s["name"]), s["data_generator"])
    js += "console.log(JSON.stringify(out));\n"
    f = tmp_path / "gen.js"
    f.write_text(js)
    res = subprocess.run([NODE, str(f)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert len(out["Import price"]) == 9 and len(out[BATTERY]) == 9  # 8 + closing point


def _charts():
    view = yaml.safe_load(VIEW.read_text())
    return [c for sec in view["sections"] for c in sec["cards"] if c["type"] == "custom:apexcharts-card"]


def test_charts_share_range_and_axis_width():
    """Stacked charts line up: same span and reset range, one y-axis of fixed width each.

    Checked in a real render (installed apexcharts-card, headless Chrome) on 30 Nov 2026:
    - `chart.group` must not be used: apexcharts pushes one chart's options (axis, colours) to
      the others in the group, so all three showed the SOC axis in red.
    - the card's `yaxis:` list is copied per series as hidden axes, and `labels.minWidth` then
      counts once per series (6 x in the price chart); hence a single `apex_config.yaxis` object.
    """
    charts = _charts()
    assert len(charts) == 3
    for c in charts:
        assert (c["graph_span"], c["span"]) == ("36h", {"offset": "+24h"})
        apex = c["apex_config"]
        assert "group" not in apex["chart"] and "id" not in apex["chart"]
        rng = lambda a: (a["xaxis"]["min"], a["xaxis"]["max"])  # noqa: E731
        assert rng(apex) == rng(charts[0]["apex_config"])
        assert "yaxis" not in c and isinstance(apex["yaxis"], dict)
        assert apex["yaxis"]["labels"] == {"minWidth": 48, "maxWidth": 48}
        assert all("yaxis_id" not in s for s in c["series"])


def test_export_line_hidden_when_equal_within_rounding(tmp_path):
    if NODE is None:
        pytest.skip("node not installed")
    plan = _plan_state()
    for q in plan["attributes"]["quarters"]:
        q["export_ct"] = q["price_ct"] - 0.1  # netting, rounded separately
    gen = next(s for s in _series() if s["name"] == "Export price")["data_generator"]
    f = tmp_path / "gen.js"
    f.write_text("const entity=%s;const hass={states:{}};console.log(JSON.stringify((function(){%s})()));"
                 % (json.dumps(plan), gen))
    res = subprocess.run([NODE, str(f)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    assert json.loads(res.stdout) == []


DETAILS = VIEW.parent / "powerplanner-details-view.yaml"


def test_details_view_holds_the_tables_and_the_overview_does_not():
    over, det = VIEW.read_text(), DETAILS.read_text()
    det_view = yaml.safe_load(det)
    assert det_view["type"] == "sections" and det_view["path"] == "powerplanner-details"
    for key in ("'segments'", "sensor.powerplanner_history", "'days'", "sensor.powerplanner_terminal_value"):
        assert key in det, key
    # The overview keeps only a compact list of actions, no explanation tables.
    assert "g.explanation }} |" not in over and "| When | What |" not in over


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_tooltip_explains_the_hovered_quarter(tmp_path):
    charts = _charts()
    tips = [c["apex_config"]["tooltip"]["custom"] for c in charts if "custom" in c["apex_config"].get("tooltip", {})]
    # apexcharts-card v3: [[[ ]]] code is a function body (hass, states, user, variables) that returns
    # the tooltip function; `EVAL:` is deprecated.
    assert len(tips) == 2 and all(t.strip().startswith("[[[") and t.strip().endswith("]]]") for t in tips)
    plan, hist = _plan_state(), _history_state()
    plan["attributes"]["quarters"][4]["explanation"] = "avoid import at 34.0 ct"
    t_plan = plan["attributes"]["quarters"][4]["start"]
    t_hist = hist["attributes"]["quarters"][1]["start"]
    body = tips[0].strip()[3:-3]
    js = ("const H={states:{'sensor.powerplanner_plan':%s,'sensor.powerplanner_history':%s}};\n"
          "global.document={querySelector:()=>({hass:H})};\n"
          "const make=(h)=>new Function('hass','states','user','variables',%s)(h,h&&h.states,null,{});\n"
          "const f=make(null);\n"
          "const w=x=>({globals:{seriesX:[[x]]}});\n"
          "const out=[f({seriesIndex:0,dataPointIndex:0,w:w(Date.parse(%s)+899000)}),"
          "f({seriesIndex:0,dataPointIndex:0,w:w(Date.parse(%s))}), f({seriesIndex:0,dataPointIndex:0,w:w(0)})];\n"
          "global.document={querySelector:()=>null};\n"  # no frontend element: the card's hass is used
          "out.push(make(H)({seriesIndex:0,dataPointIndex:0,w:w(Date.parse(%s))}));\n"
          "console.log(JSON.stringify(out));"
          % (json.dumps(plan), json.dumps(hist), json.dumps(body), json.dumps(t_plan), json.dumps(t_hist),
             json.dumps(t_plan)))
    f = tmp_path / "tip.js"
    f.write_text(js)
    res = subprocess.run([NODE, str(f)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    future, past, none, fallback = json.loads(res.stdout)
    assert "avoid import at 34.0 ct" in fallback
    assert "avoid import at 34.0 ct" in future
    # Inside a window the tooltip says the battery covers the load there, and labels the quarter's
    # own plan, so a green quarter planned "idle" is not a contradiction (21 Dec 2026).
    assert "Discharge window: covers the house load, 0.50 kWh" in future
    assert "This quarter on its own: discharge 1.00 kW" in future
    assert "discharge 1.00 kW measured" in past and "Price 41.0 ct" in past
    assert "Price" not in none  # no data for that time: only the time
    assert tips[0] == tips[1], "price and battery chart explain quarters the same way"


def test_coming_up_lists_actions_or_says_why_not():
    jinja2 = pytest.importorskip("jinja2")
    view = yaml.safe_load(VIEW.read_text())
    card = next(c for s in view["sections"] for c in s["cards"]
                if c["type"] == "markdown" and "Coming up" in str(s["cards"][0].get("heading")))
    env = jinja2.Environment()
    env.filters["timestamp_custom"] = lambda t, f: __import__("datetime").datetime.utcfromtimestamp(t).strftime(f)
    segs = [{"start": "2026-12-05T13:00:00+00:00", "end": "2026-12-05T16:00:00+00:00", "mode": "IDLE",
             "explanation": "hold: a stored kWh is worth 46 ct later", "battery_kwh": 0.0,
             "min_price_ct": 40.0, "max_price_ct": 44.0},
            {"start": "2026-12-05T16:00:00+00:00", "end": "2026-12-05T18:30:00+00:00", "mode": "DISCHARGE",
             "explanation": "x", "battery_kwh": 2.33, "min_price_ct": 45.4, "max_price_ct": 52.4}]
    env.globals.update(as_timestamp=lambda s: __import__("datetime").datetime.fromisoformat(s).timestamp(),
                       states=lambda e: "2026-12-06T23:00:00+00:00",
                       state_attr=lambda e, a: segs)
    out = env.from_string(card["content"]).render()
    assert "Discharge 2.3 kWh" in out and "at 45–52 ct" in out and "IDLE" not in out
    segs.pop()
    out = env.from_string(card["content"]).render()
    assert "Nothing planned until" in out and "worth 46 ct later" in out  # failure 7: never silent


def test_price_chart_hatches_windows_and_fills_actions_solid():
    """21 Dec 2026: a green window quarter looked like planned discharge. Windows are hatched,
    actions solid; apexcharts' fill.type is a list by series position, so it must match the series."""
    chart = next(c for c in _charts() if "fill" in c["apex_config"])
    names = [x["name"] for x in chart["series"]]
    types = chart["apex_config"]["fill"]["type"]
    assert len(types) == len(names)
    for n, t in zip(names, types):
        assert (t == "pattern") == ("window" in n.lower()), (n, t)
