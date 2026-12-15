"""Experiment harness: `uv run run.py <exp> [<config>] [--rep N | --reps N]`.

Examples:
  uv run run.py exp3 reservation-8 --rep 0     one run
  uv run run.py exp3 --reps 3                  the full 3 modes x {1, 8, 32} x 3 grid
Output: experiments/results/<exp>/<config>/rep<N>/{samples.csv,results.json}
"""

import argparse
import sys
from pathlib import Path

from experiments import exp3

OUT = Path(__file__).parent / "results"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("exp", choices=["exp3"])
    ap.add_argument("config", nargs="?", help="e.g. post-call-32; omit for the whole grid")
    ap.add_argument("--rep", type=int, help="run only this repetition")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--skip-done", action="store_true", help="skip runs with a results.json")
    a = ap.parse_args()

    configs = exp3.configs()
    if a.config:
        mode, _, n = a.config.rpartition("-")
        if (mode, int(n)) not in configs:
            ap.error(f"unknown config {a.config}")
        configs = [(mode, int(n))]
    reps = [a.rep] if a.rep is not None else list(range(a.reps))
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
