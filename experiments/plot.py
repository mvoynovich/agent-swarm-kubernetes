"""Draw every experiment figure from experiments/results/ (`uv run plot.py`).

Figures go to experiments/figures/. Each figure also prints its numbers as a table, so the
values in the report come from the same code as the plot.
"""

import json
import statistics
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).parent
RESULTS, FIGURES = ROOT / "results", ROOT / "figures"

# Default validated categorical slots 1-3 (dataviz reference palette, light surface).
SERIES = {"reservation": "#257de0", "post-call": "#f47230", "self-report": "#00b894"}
MARKERS = {"reservation": "o", "post-call": "s", "self-report": "D"}
DASHES = {"reservation": "-", "post-call": "-", "self-report": (0, (4, 2))}
TEXT, TEXT2, GRID, SURFACE = "#191919", "#666666", "#e6e6e6", "#ffffff"


def load(exp: str) -> list[dict]:
    out = []
    for f in sorted((RESULTS / exp).glob("*/rep*/results.json")):
        d = json.loads(f.read_text())
        d.pop("results", None)
        out.append(d)
    return out


def exp3() -> None:
    runs = load("exp3")
    if not runs:
        print("exp3: no results yet")
        return
    by = defaultdict(list)
    for r in runs:
        by[(r["mode"], r["concurrency"])].append(r["overshoot_pct"])

    print("\nExperiment 3: overshoot % = (tokens consumed - budget) / budget")
    print(f"{'mode':12} {'N':>3} {'reps':>4} {'mean':>8} {'sd':>7}   runs")
    for (mode, n), v in sorted(by.items(), key=lambda kv: (list(SERIES).index(kv[0][0]), kv[0][1])):
        sd = statistics.stdev(v) if len(v) > 1 else 0.0
        print(
            f"{mode:12} {n:>3} {len(v):>4} {statistics.mean(v):>+8.1f} {sd:>7.1f}   "
            + " ".join(f"{x:+.1f}" for x in v)
        )

    fig, ax = plt.subplots(figsize=(6.4, 4.2), dpi=200)
    fig.patch.set_facecolor(SURFACE)
    ax.set_facecolor(SURFACE)
    ax.axhline(0, color=TEXT2, lw=1, zorder=1)
    ax.text(
        1.02,
        0,
        "budget",
        color=TEXT2,
        fontsize=8,
        va="bottom",
        ha="left",
        transform=ax.get_yaxis_transform(),
    )
    for mode, color in SERIES.items():
        ns = sorted(n for m, n in by if m == mode)
        if not ns:
            continue
        means = [statistics.mean(by[(mode, n)]) for n in ns]
        sds = [statistics.stdev(by[(mode, n)]) if len(by[(mode, n)]) > 1 else 0 for n in ns]
        ax.errorbar(
            ns,
            means,
            yerr=sds,
            color=color,
            lw=2,
            ls=DASHES[mode],
            marker=MARKERS[mode],
            ms=7,
            mec=SURFACE,
            mew=2,
            capsize=4,
            elinewidth=1.2,
            label=mode,
            zorder=3,
        )
    ax.set_xscale("log", base=2)
    ax.set_xticks([1, 8, 32], labels=["1", "8", "32"])
    ax.minorticks_off()
    ax.set_xlabel("Concurrent agents", color=TEXT2)
    ax.set_ylabel("Spend relative to budget (%)", color=TEXT2)
    ax.yaxis.grid(True, color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.tick_params(colors=TEXT2, labelsize=9)
    ax.legend(frameon=False, fontsize=9, labelcolor=TEXT, loc="upper left")
    same = all(by.get(("post-call", n)) == by.get(("self-report", n)) for n in (1, 8, 32))
    if same and ("post-call", 32) in by:
        ax.annotate(
            "post-call and self-report overlap exactly\n(same seeded calls; reports "
            "arrive within ms)",
            xy=(32, statistics.mean(by[("post-call", 32)])),
            xytext=(1.15, 28),
            color=TEXT2,
            fontsize=8,
            arrowprops={"arrowstyle": "-", "color": TEXT2, "lw": 0.8},
        )
    ax.set_title(
        "Budget overshoot by enforcement mode (mean ± sd, 3 runs)",
        color=TEXT,
        fontsize=10,
        loc="left",
    )
    fig.tight_layout()
    FIGURES.mkdir(exist_ok=True)
    fig.savefig(FIGURES / "exp3_overshoot.png")
    print(f"wrote {FIGURES / 'exp3_overshoot.png'}")


if __name__ == "__main__":
    exp3()
