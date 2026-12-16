"""Experiment harness: `uv run run.py <exp> [<config>] [--rep N | --reps N]`.

Examples:
  uv run run.py exp3 reservation-8 --rep 0     one run
  uv run run.py exp3 --reps 3                  the full 3 modes x {1, 8, 32} x 3 grid
  uv run run.py exp1 keda --rep 0              one Experiment 1 run (arms: cpu, keda)
  uv run run.py exp2 --reps 3                  noisy neighbor: none vs limits
  uv run run.py exp4 --reps 1                  node-failure demo + no-failure baseline
  uv run run.py live [a|b|ab]                  live-LLM validation (needs the live-llm secret;
                                               part b needs operator/run.sh running)
Output: experiments/results/<exp>/<config>/rep<N>/{samples.csv,results.json}
"""

import argparse
import os
import sys
from pathlib import Path

from experiments import exp1, exp2, exp3, exp4, live

OUT = Path(os.environ.get("RESULTS_DIR", Path(__file__).parent / "results"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("exp", choices=["exp1", "exp2", "exp3", "exp4", "live"])
    ap.add_argument("config", nargs="?", help="e.g. post-call-32; omit for the whole grid")
    ap.add_argument("--rep", type=int, help="run only this repetition")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--skip-done", action="store_true", help="skip runs with a results.json")
    a = ap.parse_args()
    if (
        os.environ.get("KUBE_CONTEXT", "k3d-swarm") != "k3d-swarm"
        and "RESULTS_DIR" not in os.environ
    ):
        ap.error("KUBE_CONTEXT is not k3d but RESULTS_DIR is unset; source infra/*/env.sh")

    if a.exp == "live":
        live.run(OUT, a.config or "ab")
        return 0

    reps = [a.rep] if a.rep is not None else list(range(a.reps))
    if a.exp in ("exp1", "exp2", "exp4"):
        mod = {"exp1": exp1, "exp2": exp2, "exp4": exp4}[a.exp]
        choices = exp1.ARMS if a.exp == "exp1" else mod.CONFIGS
        arms = [a.config] if a.config else list(choices)
        if any(x not in choices for x in arms):
            ap.error(f"unknown config {a.config}; choose from {choices}")
        for rep in reps:
            for arm in arms:
                if a.skip_done and (OUT / a.exp / arm / f"rep{rep}" / "results.json").exists():
                    continue
                mod.run_one(arm, rep, OUT)
        return 0

    configs = exp3.configs()
    if a.config:
        mode, _, n = a.config.rpartition("-")
        if (mode, int(n)) not in configs:
            ap.error(f"unknown config {a.config}")
        configs = [(mode, int(n))]
    for rep in reps:  # rep-major, so a partial grid still has every config
        for mode, n in configs:
            if (
                a.skip_done
                and (OUT / "exp3" / f"{mode}-{n}" / f"rep{rep}" / "results.json").exists()
            ):
                continue
            exp3.run_one(mode, n, rep, OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
