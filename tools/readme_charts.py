"""Render the README example days (tools/examples.py) as PNG charts, light and dark.

Dev only (needs matplotlib, not shipped):
  python -m tools.readme_charts            # writes docs/img/example_<key>_{light,dark}.png

Three panels on one time axis, never two y-scales on one panel:
  1. price (ct/kWh): import, export, stored value (what one more stored kWh is worth)
  2. battery power (W, + discharge, - charge) by mode, with the household net load
  3. stored energy (kWh) with the 12 % floor
Discharge and solar windows are hatched across all panels (the controller follows the meter
there); the plan's own actions are solid bars, as in the dashboard.
"""

from __future__ import annotations

from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402

from tools.examples import EXAMPLES, TZ, Result  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "docs" / "img"

# Validated categorical palette (dataviz reference instance), light and dark steps.
THEMES = {
    "light": dict(surface="#fcfcfb", ink="#0b0b0b", ink2="#52514e", muted="#898781", grid="#e1e0d9",
                  axis="#c3c2b7", band="#efeee9", band_pv="#fbf1d6", hatch="#c9c8bf", hatch_pv="#e8cf8a",
                  imp="#2a78d6", exp="#eb6834", sv="#1baf7a", grid_ch="#6250d6", pv="#eda100", dis="#008300"),
    "dark": dict(surface="#1a1a19", ink="#f0efec", ink2="#c3c2b7", muted="#898781", grid="#2c2c2a",
                 axis="#383835", band="#262624", band_pv="#2e2919", hatch="#4a4a46", hatch_pv="#6b5a2a",
                 imp="#3987e5", exp="#d95926", sv="#199e70", grid_ch="#9085e9", pv="#c98500", dis="#008300"),
}


def _bar_colour(mode: str, power: float, c: dict) -> str:
    if power > 0:
        return c["dis"]
    return c["pv"] if mode == "ABSORB_PV" else c["grid_ch"]


def render(res: Result, theme: str, path: Path) -> None:
    c = THEMES[theme]
    ex, qs, ivs = res.example, res.plan.quarters, res.intervals
    hrs = res.hours()
    edges = hrs + [hrs[-1] + 0.25]

    plt.rcParams.update({"font.family": ["Helvetica Neue", "Arial", "DejaVu Sans"],
                         "font.size": 10})
    fig, axes = plt.subplots(3, 1, figsize=(9, 6.6), sharex=True, dpi=150,
                             gridspec_kw={"height_ratios": [1.25, 1.1, 0.8], "hspace": 0.28})
    fig.patch.set_facecolor(c["surface"])
    for ax in axes:
        ax.set_facecolor(c["surface"])
        for s in ("top", "right", "left"):
            ax.spines[s].set_visible(False)
        ax.spines["bottom"].set_color(c["axis"])
        ax.tick_params(colors=c["muted"], length=0, labelsize=9)
        ax.grid(axis="y", color=c["grid"], linewidth=0.6)
        ax.set_axisbelow(True)
        for w in res.windows:
            a = w.start.astimezone(TZ)
            b = w.end.astimezone(TZ)
            x0 = a.hour + a.minute / 60
            x1 = (b.hour + b.minute / 60) or 24.0
            pv = w.kind == "absorb"
            ax.axvspan(x0, x1, facecolor=c["band_pv" if pv else "band"], edgecolor=c["hatch_pv" if pv else "hatch"],
                       hatch="///", zorder=0, lw=0)

    # 1. prices
    ax = axes[0]
    imp = [iv.p_imp * 100 for iv in ivs]
    exp = [iv.p_exp * 100 for iv in ivs]
    sv = [q.stored_value_eur_per_kwh * 100 for q in qs]
    ax.stairs(exp, edges, color=c["exp"], lw=2, label="export price", baseline=None)
    ax.stairs(imp, edges, color=c["imp"], lw=2, label="import price", baseline=None, zorder=3)
    if all(abs(a - b) < 1e-9 for a, b in zip(imp, exp)):
        ax.text(0.2, max(imp) * 1.04, "export = import (netting until 31 Dec 2026)", color=c["ink2"], fontsize=8)
    ax.stairs(sv, edges, color=c["sv"], lw=2, ls=(0, (3, 2)), label="stored value", baseline=None)
    lo = min(min(exp), 0)
    if lo < 0:
        ax.axhline(0, color=c["axis"], lw=0.8)
    ax.set_ylim(lo - 4, max(imp) * 1.12)
    ax.set_ylabel("ct/kWh", color=c["ink2"])

    # 2. battery power, household net load
    ax = axes[1]
    pw = [q.power_w for q in qs]
    cols = [_bar_colour(q.mode.value, q.power_w, c) for q in qs]
    ax.bar([h + 0.125 for h in hrs], pw, width=0.21, color=cols, linewidth=0)
    net = [(iv.load_kwh - iv.pv_kwh) * 4000 for iv in ivs]
    ax.stairs(net, edges, color=c["ink2"], lw=1.2, baseline=None)
    ax.axhline(0, color=c["axis"], lw=0.8)
    top = max(max(net), max(pw), 400)
    bot = min(min(net), min(pw), -400)
    ax.set_ylim(bot * 1.15, top * 1.25)
    ax.set_ylabel("W", color=c["ink2"])
    ax.text(0.2, top * 1.08, "+ discharge", color=c["muted"], fontsize=8, va="center")
    idle_day = not any(abs(p) > 1 for p in pw)
    if not idle_day:
        ax.text(0.2, bot * 1.02, "- charge", color=c["muted"], fontsize=8, va="bottom")
    else:
        bot = -900
        ax.set_ylim(bot, top * 1.25)
    if idle_day:
        best = max(qs, key=lambda q: q.margin_eur_per_kwh if q.margin_eur_per_kwh is not None else -9)
        bh = best.start.astimezone(TZ)
        ax.text(12, -450, f"Battery idle all day: {best.reason}\nbest quarter ({bh:%H:%M}): {best.explanation}",
                color=c["ink"], fontsize=8.5, ha="center", va="center", linespacing=1.5)

    # 3. stored energy
    ax = axes[2]
    soc = [qs[0].soc_start_kwh] + [q.soc_end_kwh for q in qs]
    ax.plot(edges, soc, color=c["ink"], lw=2)
    e_min, e_max = ex.bat.e_min, ex.bat.e_max
    ax.axhline(e_min, color=c["muted"], lw=0.8, ls=(0, (2, 2)))
    ax.text(23.9, e_min + 0.12, "floor 12 %", color=c["muted"], fontsize=8, ha="right")
    ax.set_ylim(0, e_max * 1.12)
    ax.set_ylabel("kWh", color=c["ink2"])
    ax.set_xlim(0, 24)
    ax.set_xticks(range(0, 25, 3))
    ax.set_xticklabels([f"{h:02d}:00" for h in range(0, 25, 3)])

    # Legend (always present, text in ink colours), one row above the panels.
    used = {"dis": any(p > 1 for p in pw), "grid_ch": any(p < -1 and q.mode.value != "ABSORB_PV" for p, q in zip(pw, qs)),
            "pv": any(q.mode.value == "ABSORB_PV" for q in qs)}
    handles = [plt.Line2D([], [], color=c["imp"], lw=2, label="import price"),
               plt.Line2D([], [], color=c["exp"], lw=2, label="export price"),
               plt.Line2D([], [], color=c["sv"], lw=2, ls=(0, (3, 2)), label="stored value")]
    handles += [Patch(color=c[k], label=lbl) for k, lbl in
                (("dis", "discharge"), ("grid_ch", "grid charge"), ("pv", "solar charge")) if used[k]]
    handles += [plt.Line2D([], [], color=c["ink2"], lw=1.2, label="household net load"),
                plt.Line2D([], [], color=c["ink"], lw=2, label="stored energy")]
    if any(w.kind != "absorb" for w in res.windows):
        handles.append(Patch(facecolor=c["band"], edgecolor=c["hatch"], hatch="///", lw=0, label="discharge window"))
    if any(w.kind == "absorb" for w in res.windows):
        handles.append(Patch(facecolor=c["band_pv"], edgecolor=c["hatch_pv"], hatch="///", lw=0, label="solar window"))
    leg = fig.legend(handles=handles, loc="upper left", bbox_to_anchor=(0.07, 0.925), ncol=5,
                     frameon=False, fontsize=8.5, handlelength=1.6, columnspacing=1.2)
    for t in leg.get_texts():
        t.set_color(c["ink2"])

    p = res.plan
    fig.text(0.075, 0.985, ex.title, color=c["ink"], fontsize=13, fontweight="bold", va="top")
    fig.text(0.075, 0.945, f"{ex.day:%d %b %Y}  ·  expected saving vs no battery EUR {p.savings_eur:.2f} "
             f"incl. wear  ·  tests {ex.tests}", color=c["ink2"], fontsize=9, va="top")
    fig.subplots_adjust(left=0.075, right=0.98, top=0.845, bottom=0.05)
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, facecolor=c["surface"])
    plt.close(fig)


def main() -> None:
    for ex in EXAMPLES:
        res = ex.run()
        for theme in THEMES:
            out = OUT / f"example_{ex.key}_{theme}.png"
            render(res, theme, out)
            print(out.relative_to(OUT.parents[1]))


if __name__ == "__main__":
    main()
