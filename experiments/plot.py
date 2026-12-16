"""Draw every experiment figure from experiments/results/ (`uv run plot.py`).

Figures go to experiments/figures/. Each figure also prints its numbers as a table, so the
values in the report come from the same code as the plot.
"""

import csv
import json
import os
import statistics
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).parent
RESULTS = Path(os.environ.get("RESULTS_DIR", ROOT / "results"))
FIGURES = Path(os.environ.get("FIGURES_DIR", ROOT / "figures"))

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


ARM_COLOR = {"cpu": "#f47230", "keda": "#257de0"}  # same slots as the Exp 3 figure
ARM_LABEL = {"cpu": "CPU HPA", "keda": "KEDA (lag + pending)"}


def _samples(path: Path) -> list[dict]:
    with open(path) as f:
        return [
            {k: float(v) if v not in ("", None) else None for k, v in row.items()}
            for row in csv.DictReader(f)
        ]


def _pct(xs: list[float], q: float) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))]


def exp1_metrics(run_dir: Path) -> dict:
    d = json.loads((run_dir / "results.json").read_text())
    rows = _samples(run_dir / "samples.csv")
    base = rows[0]["replicas"]
    reaction = next((r["t"] for r in rows if r["replicas"] > base), None)
    idle = total = 0.0
    for a, b in zip(rows, rows[1:], strict=False):
        total += a["replicas"] * (b["t"] - a["t"])
        if a["lag"] + a["pending"] == 0:
            idle += a["replicas"] * (b["t"] - a["t"])
    lat = d["latencies_s"]
    return {
        "p50": _pct(lat, 0.5),
        "p95": _pct(lat, 0.95),
        "reaction_s": reaction,
        "idle_pod_min": idle / 60,
        "pod_min": total / 60,
        "drain_s": next((r["t"] for r in rows if r["results"] >= d["tasks_total"]), None),
        "results": d["results_stored"],
        "rows": rows,
        "bursts": d["bursts"],
    }


def _ms(xs: list[float]) -> str:
    xs = [x for x in xs if x is not None]
    if not xs:
        return "n/a"
    if len(xs) == 1:
        return f"{xs[0]:.1f} (n=1)"
    return f"{statistics.mean(xs):.1f} ± {statistics.stdev(xs):.1f}"


def exp1() -> None:
    runs = {
        arm: [
            exp1_metrics(p)
            for p in sorted((RESULTS / "exp1" / arm).glob("rep*"))
            if (p / "results.json").exists()
        ]
        for arm in ARM_COLOR
    }
    if not any(runs.values()):
        print("exp1: no results yet")
        return
    print("\nExperiment 1: autoscaling (mean ± sd over reps)")
    print(
        f"{'arm':10} {'reps':>4} {'p50 s':>12} {'p95 s':>12} {'reaction s':>12} {'scaled':>7} "
        f"{'idle pod-min':>13} {'pod-min':>12} {'drained s':>12}"
    )
    for arm, rs in runs.items():
        if rs:
            print(
                f"{arm:10} {len(rs):>4} {_ms([r['p50'] for r in rs]):>12} "
                f"{_ms([r['p95'] for r in rs]):>12} {_ms([r['reaction_s'] for r in rs]):>12} "
                f"{sum(r['reaction_s'] is not None for r in rs)}/{len(rs):<5} "
                f"{_ms([r['idle_pod_min'] for r in rs]):>13} "
                f"{_ms([r['pod_min'] for r in rs]):>12} {_ms([r['drain_s'] for r in rs]):>12}"
            )
    print(
        "reaction = mean over the reps that scaled (n/a = none); "
        "idle = replicas while lag + pending = 0"
    )
    print("cpu reaction, where present, is a startup CPU spike, not a response to the queue")

    fig, (top, bot) = plt.subplots(
        2,
        1,
        figsize=(7.2, 5.2),
        dpi=200,
        sharex=True,
        gridspec_kw={"height_ratios": [1, 1], "hspace": 0.12},
    )
    fig.patch.set_facecolor(SURFACE)
    for arm, rs in runs.items():
        if not rs:
            continue
        rows = rs[0]["rows"]  # representative run: rep0
        t = [r["t"] for r in rows]
        top.plot(
            t,
            [r["lag"] + r["pending"] for r in rows],
            color=ARM_COLOR[arm],
            lw=2,
            label=ARM_LABEL[arm],
        )
        bot.step(
            t,
            [r["replicas"] for r in rows],
            where="post",
            color=ARM_COLOR[arm],
            lw=2,
            label=ARM_LABEL[arm],
        )
    bursts = next(rs for rs in runs.values() if rs)[0]["bursts"]
    for ax in (top, bot):
        ax.set_facecolor(SURFACE)
        for at, _ in bursts:
            ax.axvline(at, color=TEXT2, lw=0.8, ls=(0, (2, 2)), zorder=0)
        ax.yaxis.grid(True, color=GRID, lw=0.8)
        ax.set_axisbelow(True)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        for s in ("left", "bottom"):
            ax.spines[s].set_color(GRID)
        ax.tick_params(colors=TEXT2, labelsize=9)
    top.set_ylabel("Queue depth\n(waiting + in flight)", color=TEXT2, fontsize=9)
    bot.set_ylabel("Agents (replicas)", color=TEXT2, fontsize=9)
    bot.set_xlabel("Seconds since first burst (dashed: bursts of 120 tasks)", color=TEXT2)
    top.legend(frameon=False, fontsize=9, labelcolor=TEXT, loc="upper right")
    top.set_title(
        "Autoscaling on a bursty queue: CPU HPA vs KEDA (rep 0)",
        color=TEXT,
        fontsize=10,
        loc="left",
    )
    FIGURES.mkdir(exist_ok=True)
    fig.savefig(FIGURES / "exp1_autoscaling.png", bbox_inches="tight")
    print(f"wrote {FIGURES / 'exp1_autoscaling.png'}")


def exp4() -> None:
    runs = {}
    for cfg in ("failure", "baseline"):
        f = RESULTS / "exp4" / cfg / "rep0"
        if (f / "results.json").exists():
            runs[cfg] = (json.loads((f / "results.json").read_text()), _samples(f / "samples.csv"))
    if not runs:
        print("exp4: no results yet")
        return
    print("\nExperiment 4: node-failure demo")
    for cfg, (d, _) in runs.items():
        print(
            f"{cfg:9} lost {d['lost']}  dup_attempts {d['dup_attempts']}  reclaimed "
            f"{d['reclaimed_tasks']}  drained in {d['time_to_drain_s']}s  events {d['events']}"
        )

    fig, ax = plt.subplots(figsize=(6.4, 3.8), dpi=200)
    fig.patch.set_facecolor(SURFACE)
    ax.set_facecolor(SURFACE)
    colors = {"failure": "#257de0", "baseline": "#f47230"}
    labels = {"failure": "agent-1 stopped", "baseline": "no failure"}
    for cfg, (_d, rows) in runs.items():
        ax.plot(
            [r["t"] for r in rows],
            [r["results"] for r in rows],
            color=colors[cfg],
            lw=2,
            label=labels[cfg],
        )
    if "failure" in runs:
        ev = runs["failure"][0]["events"]
        for key, text in (("stop", "node stopped"), ("start", "node started")):
            if key in ev:
                ax.axvline(ev[key], color=TEXT2, lw=0.8, ls=(0, (2, 2)))
                ax.text(
                    ev[key],
                    1.01,
                    text,
                    color=TEXT2,
                    fontsize=8,
                    ha="center",
                    transform=ax.get_xaxis_transform(),
                )
    ax.yaxis.grid(True, color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    for s_ in ("top", "right"):
        ax.spines[s_].set_visible(False)
    for s_ in ("left", "bottom"):
        ax.spines[s_].set_color(GRID)
    ax.tick_params(colors=TEXT2, labelsize=9)
    ax.set_xlabel("Seconds since seeding", color=TEXT2)
    ax.set_ylabel("Results stored", color=TEXT2)
    ax.legend(frameon=False, fontsize=9, labelcolor=TEXT, loc="lower right")
    fig.tight_layout()
    FIGURES.mkdir(exist_ok=True)
    fig.savefig(FIGURES / "exp4_node_failure.png")
    print(f"wrote {FIGURES / 'exp4_node_failure.png'}")


def exp2() -> None:
    cfgs = {"none": "No limits", "limits": "Quota + team\nrate limit"}
    colors = {"none": "#f47230", "limits": "#257de0"}
    runs = {
        c: [
            json.loads((p / "results.json").read_text())
            for p in sorted((RESULTS / "exp2" / c).glob("rep*"))
            if (p / "results.json").exists()
        ]
        for c in cfgs
    }
    if not any(runs.values()):
        print("exp2: no results yet")
        return
    print("\nExperiment 2: noisy neighbor, team B (mean ± sd over reps)")
    print(
        f"{'config':8} {'reps':>4} {'B p50 s':>12} {'B p95 s':>12} {'B tasks/s':>12} "
        f"{'A tasks/s':>12}"
    )
    for c, rs in runs.items():
        if rs:
            print(
                f"{c:8} {len(rs):>4} {_ms([r['b_p50_s'] for r in rs]):>12} "
                f"{_ms([r['b_p95_s'] for r in rs]):>12} "
                f"{_ms2([r['b_throughput_per_s'] for r in rs]):>12} "
                f"{_ms2([r['a_throughput_per_s'] for r in rs]):>12}"
            )

    fig, axes = plt.subplots(1, 2, figsize=(7.2, 3.6), dpi=200)
    fig.patch.set_facecolor(SURFACE)
    present = [c for c in cfgs if runs[c]]
    panels = (
        ("b_p95_s", "Team B p95 latency (s)", "{:.0f} s"),
        ("b_throughput_per_s", "Team B throughput (tasks/s)", "{:.2f}"),
    )
    for ax, (key, title, fmt) in zip(axes, panels, strict=True):
        ax.set_facecolor(SURFACE)
        means = [statistics.mean(r[key] for r in runs[c]) for c in present]
        sds = [
            statistics.stdev([r[key] for r in runs[c]]) if len(runs[c]) > 1 else 0 for c in present
        ]
        x = range(len(present))
        ax.bar(
            x,
            means,
            width=0.55,
            color=[colors[c] for c in present],
            yerr=sds,
            error_kw={"ecolor": TEXT2, "elinewidth": 1, "capsize": 3},
            zorder=2,
        )
        for i, (mu, sd) in enumerate(zip(means, sds, strict=True)):
            ax.text(
                i, mu + sd + max(means) * 0.03, fmt.format(mu), ha="center", color=TEXT, fontsize=9
            )
        if key == "b_throughput_per_s":
            rate = runs[present[0]][0]["b_rate"]
            ax.axhline(rate, color=TEXT2, lw=0.8, ls=(0, (2, 2)), zorder=1)
            ax.text(
                len(present) - 0.5,
                rate,
                f" arrival\n {rate}/s",
                color=TEXT2,
                fontsize=8,
                va="center",
            )
        ax.set_xticks(list(x), [cfgs[c] for c in present])
        ax.set_title(title, color=TEXT, fontsize=10, loc="left")
        ax.set_ylim(0, max(m_ + s_ for m_, s_ in zip(means, sds, strict=True)) * 1.18)
        ax.yaxis.grid(True, color=GRID, lw=0.8)
        ax.set_axisbelow(True)
        for s_ in ("top", "right"):
            ax.spines[s_].set_visible(False)
        for s_ in ("left", "bottom"):
            ax.spines[s_].set_color(GRID)
        ax.tick_params(colors=TEXT2, labelsize=9)
    n = max(len(rs) for rs in runs.values())
    fig.suptitle(
        f"Noisy neighbor: team A floods a shared 6 calls/s provider (mean ± sd, {n} runs)",
        color=TEXT,
        fontsize=10,
        x=0.02,
        ha="left",
    )
    FIGURES.mkdir(exist_ok=True)
    fig.tight_layout()
    fig.savefig(FIGURES / "exp2_noisy_neighbor.png", bbox_inches="tight")
    print(f"wrote {FIGURES / 'exp2_noisy_neighbor.png'}")


def live() -> None:
    f = RESULTS / "live" / "calls.json"
    if not f.exists():
        print("live: no results yet")
        return
    calls = json.loads(f.read_text())
    res = json.loads((RESULTS / "live" / "results.json").read_text())
    a = res["part_a"]
    print(f"\nLive validation: mock vs {a['live_provider']} ({a['n']} identical prompts)")
    for k in ("mock", "live"):
        m = a[k]
        print(
            f"{k:5} ok {m['ok']}/{m['calls']}  p50 {m['latency_p50_s']}s  p95 {m['latency_p95_s']}s"
            f"  completion median {m['completion_tokens_median']}  prompt median "
            f"{m['prompt_tokens_median']}  truncated {m['truncated_at_max_tokens']}"
        )
    print(f"live spend this run ${a['spend_this_run_usd']:.4f} (cap ${a['cap_usd']})")
    if "part_b" in res:
        print(f"end-to-end live AgentSwarm: {res['part_b']}")

    colors = {"mock": "#257de0", "live": "#f47230"}
    labels = {"mock": "mock", "live": a["live_provider"]}
    fig, axes = plt.subplots(1, 2, figsize=(9.6, 3.8), dpi=200)
    fig.patch.set_facecolor(SURFACE)
    for ax, key, xlabel in (
        (axes[0], "latency_s", "Call latency (s)"),
        (axes[1], "completion_tokens", "Completion tokens per call"),
    ):
        ax.set_facecolor(SURFACE)
        for k in ("mock", "live"):
            xs = sorted(r[key] for r in calls[k] if r["status"] == 200)
            ys = [(i + 1) / len(xs) for i in range(len(xs))]
            ax.step(xs, ys, where="post", color=colors[k], lw=2, label=labels[k])
        ax.yaxis.grid(True, color=GRID, lw=0.8)
        ax.set_axisbelow(True)
        for s_ in ("top", "right"):
            ax.spines[s_].set_visible(False)
        for s_ in ("left", "bottom"):
            ax.spines[s_].set_color(GRID)
        ax.tick_params(colors=TEXT2, labelsize=9)
        ax.set_xlabel(xlabel, color=TEXT2)
        ax.set_ylabel("Fraction of calls", color=TEXT2)
        ax.set_ylim(0, 1.02)
    axes[1].axvline(a["max_tokens"], color=TEXT2, lw=0.8, ls=(0, (2, 2)))
    axes[1].text(
        a["max_tokens"],
        1.03,
        "max_tokens",
        color=TEXT2,
        fontsize=8,
        ha="center",
        transform=axes[1].get_xaxis_transform(),
    )
    axes[0].legend(frameon=False, fontsize=9, labelcolor=TEXT, loc="lower right")
    fig.tight_layout()
    FIGURES.mkdir(exist_ok=True)
    fig.savefig(FIGURES / "live_validation.png")
    print(f"wrote {FIGURES / 'live_validation.png'}")


def _ms2(xs: list[float]) -> str:
    sd = statistics.stdev(xs) if len(xs) > 1 else 0.0
    return f"{statistics.mean(xs):.2f} ± {sd:.2f}"


if __name__ == "__main__":
    import sys

    which = sys.argv[1:] or ["exp1", "exp2", "exp3", "exp4", "live"]
    for name in which:
        {"exp1": exp1, "exp2": exp2, "exp3": exp3, "exp4": exp4, "live": live}[name]()
