"""Screenshot the overview dashboard's charts with an example day (README image). Dev only.

Runs a README example day (tools/examples.py) through the real planner, turns it into the states
of sensor.powerplanner_plan and sensor.powerplanner_history as they would look at `--now` (the
morning executed as planned, the rest as the plan), and renders the three apexcharts cards of
docs/powerplanner-view.yaml in headless Chrome, light and dark. Only the time span is changed for
the picture: 12 h back and 12 h ahead (the example is one day).

The apexcharts-card bundle is not in the repo (MIT, 1.8 MB): download it from your own Home
Assistant (/local/community/apexcharts-card/apexcharts-card.js) and pass its path.

  .venv-ha314/bin/python -m tools.dashboard_screenshot --card-js /path/apexcharts-card.js
      [--example two_peaks] [--now 12:00] [--chrome "/Applications/Google Chrome.app/..."]
"""

from __future__ import annotations

import argparse
import copy
import functools
import http.server
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "custom_components" / "powerplanner"))
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from core.summary import quarter_rows, segments  # noqa: E402
from tools.examples import TZ, by_key  # noqa: E402

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
OUT = ROOT / "docs" / "img"
THEMES = {
    "light": {"bg": "#fafafa", "vars": {"--card-background-color": "#ffffff", "--primary-text-color": "#212121",
                                        "--secondary-text-color": "#727272", "--divider-color": "rgba(0,0,0,.12)"}},
    "dark": {"bg": "#111111", "vars": {"--card-background-color": "#1c1c1c", "--primary-text-color": "#e1e1e1",
                                       "--secondary-text-color": "#9b9b9b", "--divider-color": "rgba(225,225,225,.12)"}},
}


def states(example: str, now_local: str) -> tuple[dict, int]:
    """Plan and history states at `now_local` (HH:MM) of the example day; returns (states, now ms)."""
    res = by_key(example).run()
    day = res.example.day.astimezone(TZ)
    hh, mm = (int(x) for x in now_local.split(":"))
    now = day.replace(hour=hh, minute=mm, second=0, microsecond=0)
    rows = quarter_rows(res.plan, res.intervals)
    wins = [w.to_dict() for w in res.windows]
    in_win = lambda t: next((w["kind"] for w in wins  # noqa: E731
                             if datetime.fromisoformat(w["start"]) <= t < datetime.fromisoformat(w["end"])), None)
    future = [r for r in rows if datetime.fromisoformat(r["start"]) >= now]
    hist = []
    soc = res.plan.quarters[0].soc_start_kwh
    for r, q in zip(rows, res.plan.quarters):
        t = datetime.fromisoformat(r["start"])
        if t >= now:
            break
        net_w = round((r["net_load_kwh"] or 0) * 4000)
        hist.append({"start": r["start"], "mode": r["mode"], "reason": r["reason"], "window": in_win(t),
                     "power_w": r["power_w"], "dispatch_w": r["power_w"], "price_ct": r["price_ct"],
                     "export_ct": r["export_ct"], "value_ct": r["value_ct"], "soc_kwh": round(soc, 3),
                     "battery_w": r["power_w"], "grid_w": net_w - r["power_w"], "load_w": net_w,
                     "forecast_load_w": net_w})
        soc = q.soc_end_kwh
    bat = res.example.bat
    plan = {"entity_id": "sensor.powerplanner_plan", "state": str(len(future)), "attributes": {
        "quarters": future, "windows": [w for w in wins if datetime.fromisoformat(w["end"]) > now],
        "segments": [s.to_dict() for s in segments(res.plan, res.intervals)
                     if datetime.fromisoformat(s.end.isoformat()) > now],
        "battery": {"capacity_kwh": bat.capacity_kwh, "max_charge_w": bat.max_charge_w,
                    "max_discharge_w": bat.max_discharge_w}}}
    history = {"entity_id": "sensor.powerplanner_history", "state": str(len(hist)), "attributes": {"quarters": hist}}
    return {"sensor.powerplanner_plan": plan, "sensor.powerplanner_history": history}, int(now.timestamp() * 1000)


def chart_cards() -> list:
    view = yaml.safe_load((ROOT / "docs" / "powerplanner-view.yaml").read_text())
    cards = [c for s in view["sections"] for c in s["cards"] if c.get("type") == "custom:apexcharts-card"]
    out = []
    for c in cards:
        c = copy.deepcopy(c)
        c["graph_span"], c["span"] = "24h", {"offset": "+12h"}
        c["apex_config"]["xaxis"]["min"] = "[[[ return Date.now() - 12 * 3600000 ]]]"
        c["apex_config"]["xaxis"]["max"] = "[[[ return Date.now() + 12 * 3600000 ]]]"
        c["apex_config"]["chart"]["toolbar"] = {"show": False}
        out.append(c)
    return out


def page(st: dict, now_ms: int, theme: str) -> str:
    t = THEMES[theme]
    css = ";".join(f"{k}:{v}" for k, v in t["vars"].items())
    hass = {"states": st, "language": "en", "themes": {"darkMode": theme == "dark"},
            "locale": {"language": "en", "number_format": "language", "time_format": "24", "first_weekday": "monday"},
            "config": {"time_zone": "Europe/Amsterdam", "unit_system": {"temperature": "°C"}}, "user": {"is_admin": True}}
    return f"""<!doctype html><html style="{css}"><head><meta charset=utf-8>
<style>body{{margin:0;background:{t['bg']};font-family:Roboto,Helvetica,Arial,sans-serif;width:960px}}
.c{{margin:10px 12px;background:var(--card-background-color);border-radius:12px;padding:4px 0}}</style></head><body>
<home-assistant></home-assistant><div id=root></div>
<script>
const RealDate = Date, FIX = {now_ms};
window.Date = class extends RealDate {{ constructor(...a) {{ a.length ? super(...a) : super(FIX); }} static now() {{ return FIX; }} }};
const hass = Object.assign({json.dumps(hass)}, {{callWS: async () => ({{}}), callApi: async () => [],
  connection: {{subscribeMessage: async () => () => {{}}, subscribeEvents: async () => () => {{}}}},
  localize: k => k, formatEntityState: s => s.state, entities: {{}}, devices: {{}}}});
document.querySelector('home-assistant').hass = hass;
</script>
<script type=module>
import './apexcharts-card.js';
await customElements.whenDefined('apexcharts-card');
for (const cfg of {json.dumps(chart_cards())}) {{
  const d = document.createElement('div'); d.className = 'c'; document.getElementById('root').appendChild(d);
  const el = document.createElement('apexcharts-card'); el.setConfig(cfg); el.hass = hass; d.appendChild(el);
}}
</script></body></html>"""


def shoot(chrome: str, url: str, out: Path, height: int) -> None:
    out.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory() as prof:
        p = subprocess.Popen([chrome, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
                              "--no-default-browser-check", "--disable-extensions", f"--user-data-dir={prof}",
                              f"--window-size=960,{height}", "--virtual-time-budget=8000", "--force-device-scale-factor=2",
                              f"--screenshot={out}", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):  # Chrome may stay up after writing the file
            if out.exists() and out.stat().st_size > 0:
                time.sleep(0.5)
                break
            time.sleep(1)
        p.kill()
    if not out.exists():
        raise SystemExit(f"no screenshot written: {out}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--card-js", required=True)
    ap.add_argument("--example", default="two_peaks")
    ap.add_argument("--now", default="12:00", help="local time on the example day")
    ap.add_argument("--chrome", default=CHROME)
    ap.add_argument("--height", type=int, default=860)
    a = ap.parse_args()
    st, now_ms = states(a.example, a.now)
    with tempfile.TemporaryDirectory() as d:
        shutil.copy(a.card_js, Path(d) / "apexcharts-card.js")
        for theme in THEMES:
            (Path(d) / f"{theme}.html").write_text(page(st, now_ms, theme))
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=d)
        handler.log_message = lambda *args: None
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            for theme in THEMES:
                out = OUT / f"dashboard_{theme}.png"
                shoot(a.chrome, f"http://127.0.0.1:{srv.server_port}/{theme}.html", out, a.height)
                print(out)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    main()
