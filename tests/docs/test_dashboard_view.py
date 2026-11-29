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


def _plan_state() -> dict:
    t0 = 1795960800000  # ms, a quarter boundary
    quarters = []
    for i in range(8):
        start = t0 + i * 900000
        iso = __import__("datetime").datetime.fromtimestamp(start / 1000, __import__("datetime").timezone.utc).isoformat()
        quarters.append({"start": iso, "mode": "CHARGE_GRID" if i == 0 else ("DISCHARGE" if i in (4, 6) else "IDLE"),
                         "power_w": -1500 if i == 0 else (1000 if i in (4, 6) else 0), "soc_end_kwh": 2.0,
                         "price_ct": 30.0 + i, "export_ct": 3.0, "net_load_kwh": 0.4, "value_ct": 33.0})
    windows = [{"kind": "discharge", "start": quarters[3]["start"], "end": quarters[7]["start"]}]
    return {"entity_id": "sensor.powerplanner_plan", "state": "8",
            "attributes": {"quarters": quarters, "windows": windows,
                           "battery": {"capacity_kwh": 5.12, "max_discharge_w": 1000}}}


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
    js = "const entity=" + json.dumps(_plan_state()) + ";\nconst out={};\n"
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
    win = [p for p in out["Discharge window"] if p[1] is not None]
    assert len(win) == 8  # 4 quarters in the window, 2 points each (stepped fill)
    assert [p for p in out["Grid charge"] if p[1] is not None][0][1] == 30.0
