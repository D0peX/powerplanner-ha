"""Replay a quarter CSV (CLAUDE.md section 8b) through the planner.

Compares three cases over the same quarters:
  - no battery: household net load straight from the grid
  - recorded: what the installed battery/EMS actually did (from the CSV)
  - powerplanner: rolling re-plan every quarter with only the prices that were published at
    that moment (tomorrow until 24:00 becomes known at --publish-hour, default 15:00 local)

The simulation itself is `core/simulate.py` (also used by the HA sizing mode); this tool only
reads the CSV, writes the optional decision log and prints the report.

Usage:
  python -m tools.backtest QUARTERS.csv [--wear 0.056] [--eta 0.83] [--start-soc 0.5] ...
"""

from __future__ import annotations

import argparse
import csv
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "custom_components" / "powerplanner"))

from core.models import BatterySpec, PlannerConfig  # noqa: E402
from core.simulate import DEFAULT_TZ as TZ, Forecaster, Row, known_until, run  # noqa: E402,F401
from core.tariff import NL_2025, NL_2026, NL_2027, TariffPeriod, TariffProfile  # noqa: E402


def read_rows(path: str, export_price: Optional[float], scenario: str = "asis",
              export_vat: bool = True, export_fee: float = 0.0) -> List[Row]:
    """Read quarter rows. scenario:
    asis    p_exp from the CSV, else = p_imp (saldering, 2026)
    nl2027  recover the market price from the all-in import price (NL_2025/NL_2026 components),
            keep p_imp, set p_exp = market export price under NL_2027 (no netting)
    """
    src = TariffProfile([NL_2025, NL_2026])
    dst = TariffProfile([TariffPeriod(NL_2025.valid_from, NL_2027.energy_tax, NL_2027.purchase_fee,
                                      NL_2027.vat, False, export_fee, export_vat)])
    rows = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            if r["p_imp_eur_kwh"] in ("", "None"):
                continue
            p_imp = float(r["p_imp_eur_kwh"])
            ts = datetime.fromisoformat(r["ts"])
            if scenario == "nl2027":
                m = src.market_from_import(p_imp, ts)
                p_imp, p_exp = dst.import_price(m, ts), dst.export_price(m, ts)
            elif export_price is not None:
                p_exp = export_price
            elif r.get("p_exp_eur_kwh"):
                p_exp = float(r["p_exp_eur_kwh"])
            else:
                p_exp = p_imp  # saldering (until end 2026)
            rows.append(Row(ts, p_imp, p_exp,
                            float(r["grid_import_kwh"]), float(r["grid_export_kwh"]),
                            float(r["pv_kwh"]) if r.get("pv_kwh") else None,
                            float(r["batt_charge_kwh"]), float(r["batt_discharge_kwh"]),
                            float(r["soc_pct"]) if r.get("soc_pct") not in (None, "", "None") else None))
    return rows


def report(res: dict, bat: BatterySpec, cfg: PlannerConfig) -> str:
    val = res["mean_price"] * bat.eta_d  # neutral value of 1 DC kWh left in the battery

    def block(name, cost, wear, dsoc, ch, dis, extra=""):
        gain = res["baseline"] - cost - wear
        adj = gain + dsoc * val
        return (f"{name:<14} grid EUR {cost:7.2f}  wear EUR {wear:5.2f}  gain vs no battery EUR {gain:6.2f}"
                f"  (SOC change {dsoc:+.2f} kWh -> adjusted EUR {adj:6.2f})\n"
                f"{'':<14} charged {ch:5.2f} kWh, discharged {dis:5.2f} kWh, "
                f"~{dis / (bat.usable_kwh * bat.eta_d):.1f} cycles{extra}")

    days = (res["end"] - res["start"]).total_seconds() / 86400 + 0.25 / 24
    lines = [
        f"Backtest {res['start']:%Y-%m-%d %H:%M} .. {res['end']:%Y-%m-%d %H:%M} UTC, "
        f"{res['quarters']} quarters ({days:.1f} days), mean import price {res['mean_price'] * 100:.1f} ct",
        f"Params: eta_rt {bat.eta_rt}, wear {bat.wear_eur_per_kwh * 100:.1f} ct/kWh, "
        f"min_margin {cfg.min_margin_eur_per_kwh * 100:.1f} ct, "
        f"limits {bat.max_charge_w:.0f}/{bat.max_discharge_w:.0f} W, usable {bat.usable_kwh:.2f} kWh",
        "",
        f"{'no battery':<14} grid EUR {res['baseline']:7.2f}",
        block("recorded", res["rec_cost"], res["rec_wear"], res["rec_dsoc"], res["rec_ch"], res["rec_dis"],
              f"; avg charge {res['rec_avg_ch'] * 100:.1f} ct, avg discharge {res['rec_avg_dis'] * 100:.1f} ct, "
              f"{res['rec_both']} quarters with charge+discharge"),
        block("powerplanner", res["sim_cost"], res["sim_wear"], res["sim_dsoc"], res["sim_ch"], res["sim_dis"],
              f"; stored_cost at end {res['stored_cost'] * 100:.1f} ct/kWh\n"
              f"{'':<14} load {res['load']}, execution {res['execution']}"
              + (f" (window tol {res['tol'] * 100:.1f} ct)" if res['execution'] == 'follow' else "")
              + f": battery->grid {res['batt_to_grid']:.2f} kWh, grid->battery in PV mode "
              f"{res['grid_to_batt_unplanned']:.2f} kWh, {res['switches']} switches\n"
              f"{'':<14} grid export {res['exp_total']:.1f} kWh, of which absorbable inside a discharge "
              f"window {res['exp_in_dis_win']:.2f} kWh (worth up to EUR {res['exp_in_dis_win_val']:.2f})"
              + (f"\n{'':<14} standby {res['standby_w']:.1f} W (planner {'knows' if bat.standby_w else 'ignores'}"
                 f" it): {res['standby_kwh']:.1f} kWh, of which {res['standby_grid_kwh']:.1f} kWh from the grid "
                 f"at the floor" if res['standby_w'] else "")),
    ]
    if res["implied_eta"]:
        lines.append(f"{'':<14} implied round-trip efficiency from energy and SOC: {res['implied_eta']:.3f} "
                     f"(set {bat.eta_rt}; SOC is 1 % = {bat.capacity_kwh / 100:.2f} kWh resolution)")
    lines += ["", f"Per {res['group']} (local), gain vs no battery incl. wear, not SOC-adjusted:",
              f"  {'date':<10} {'baseline':>9} {'recorded':>9} {'powerplanner':>13}"]
    for day, (b, r, s) in sorted(res["daily"].items()):
        lines.append(f"  {day} {b:9.2f} {b - r:9.2f} {b - s:13.2f}")
    soc_note = ("Recorded SOC change from SOC data; powerplanner starts at the recorded SOC."
                if res["soc_known"] else
                f"Recorded SOC change implied at eta_rt {bat.eta_rt} (no SOC in data).")
    lines += [
        "",
        ("Caveats: powerplanner uses perfect net-load foresight (oracle). " if res["load"] == "oracle" else
         "Load: planned on a 7-day median forecast, executed against the real load. ") + soc_note,
        "Adjusted = gain + SOC change valued at mean price x eta_d. Import/export within a quarter are",
        "netted for no-battery and powerplanner, not for recorded (real registers). Hourly-statistics",
        "periods net battery charge/discharge within each hour.",
    ]
    return "\n".join(lines)


def read_temp(path: str) -> dict:
    """Hourly outdoor temperature keyed by UTC hour start."""
    out = {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            v = r.get("mean")
            if v in (None, "", "None"):
                continue
            if r.get("start_utc_ms"):
                ts = datetime.fromtimestamp(int(r["start_utc_ms"]) / 1000, timezone.utc)
            else:
                ts = datetime.fromisoformat(r["ts"]).astimezone(timezone.utc)
            out[ts.replace(minute=0, second=0, microsecond=0)] = float(v)
    return out


def main(argv: Optional[Sequence[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input")
    ap.add_argument("--capacity", type=float, default=5.12)
    ap.add_argument("--min-soc", type=float, default=0.12)
    ap.add_argument("--max-soc", type=float, default=1.0)
    ap.add_argument("--max-charge-w", type=float, default=1500)
    ap.add_argument("--max-discharge-w", type=float, default=1000)
    ap.add_argument("--eta", type=float, default=0.83, help="round-trip efficiency")
    ap.add_argument("--wear", type=float, default=0.0397,
                    help="EUR per AC kWh discharged (default: reference battery, EUR 1000 / "
                         "(6000 cycles x 5.12 kWh x 0.9 DoD x eta_d))")
    ap.add_argument("--min-margin", type=float, default=0.03)
    ap.add_argument("--start-soc", type=float,
                    help="fraction of usable energy at start (default: recorded SOC, else 0.5)")
    ap.add_argument("--export-price", type=float, help="fixed export price EUR/kWh (default: = import)")
    ap.add_argument("--publish-hour", type=int, default=15,
                    help="local hour from which tomorrow (until 24:00) is known; EPEX: 15")
    ap.add_argument("--out", help="per-quarter decision log CSV")
    ap.add_argument("--scenario", choices=["asis", "nl2027"], default="asis",
                    help="asis: prices as in CSV (2026 saldering); nl2027: same market prices, no netting")
    ap.add_argument("--no-export-vat", action="store_true", help="nl2027: export credit without VAT")
    ap.add_argument("--export-fee", type=float, default=0.0, help="nl2027: feed-in cost EUR/kWh excl. VAT")
    ap.add_argument("--replan-every", type=int, default=1, help="re-plan every N quarters (4 for hourly data)")
    ap.add_argument("--load", choices=["oracle", "forecast"], default="oracle",
                    help="oracle: perfect net-load foresight; forecast: 7-day median per hour, like live")
    ap.add_argument("--execution", choices=["fixed", "follow"], default="fixed",
                    help="fixed: plan power as setpoint; follow: windows + budget, follow the real load")
    ap.add_argument("--tol", type=float, default=0.01, help="window price tolerance EUR/kWh (follow)")
    ap.add_argument("--standby-w", type=float, default=0.0,
                    help="simulated battery self-consumption W (reference install: ~7.2)")
    ap.add_argument("--plan-standby", action="store_true", help="planner knows --standby-w")
    ap.add_argument("--temp", help="CSV with hourly outdoor temperature (start_utc_ms or ts, mean): "
                    "degree-day correction of the load forecast")
    a = ap.parse_args(argv)
    bat = BatterySpec(a.capacity, a.min_soc, a.max_soc, a.max_charge_w, a.max_discharge_w, a.eta, a.wear,
                      standby_w=a.standby_w if a.plan_standby else 0.0)
    cfg = PlannerConfig(min_margin_eur_per_kwh=a.min_margin)
    rows = read_rows(a.input, a.export_price, a.scenario, not a.no_export_vat, a.export_fee)
    print(f"Scenario: {a.scenario}" + (f" (export VAT {'off' if a.no_export_vat else 'on'}, "
                                        f"fee {a.export_fee * 100:.1f} ct)" if a.scenario == "nl2027" else ""))
    res = run(rows, bat, cfg, a.start_soc, a.publish_hour, a.replan_every, a.load, a.execution, a.tol,
              read_temp(a.temp) if a.temp else None, a.standby_w, keep_log=bool(a.out))
    if a.out:
        with open(a.out, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(res["log"][0]))
            w.writeheader()
            w.writerows(res["log"])
    print(report(res, bat, cfg))


if __name__ == "__main__":
    main()
