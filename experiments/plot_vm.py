"""Experiment 4 on k3d vs the Multipass VMs (`uv run plot_vm.py`) -> figures-vm/."""

import json

import plot as p
from plot import plt

VM, K3D = p.ROOT / "results-vm" / "exp4", p.ROOT / "results" / "exp4"
OUT = p.ROOT / "figures-vm" / "exp4_k3d_vs_vm.png"
LINES = {"baseline": ("no failure", "#f47230", "-"), "failure": ("node stopped", "#257de0", "-"),
         "poweroff": ("node powered off", "#00b894", (0, (4, 2)))}  # fmt: skip

fig, axes = plt.subplots(1, 2, figsize=(9.6, 4), dpi=200, sharey=True, sharex=True)
for ax, root, title in (
    (axes[0], K3D, "k3d containers (1 run each)"),
    (axes[1], VM, "Multipass VMs (3 runs each)"),
):
    for cfg, (label, color, ls) in LINES.items():
        for i, d in enumerate(sorted((root / cfg).glob("rep*"))):
            rows = p._samples(d / "samples.csv")
            ax.plot([r["t"] for r in rows], [r["results"] for r in rows], color=color, ls=ls,
                    lw=1.6, label=label if i == 0 else None)  # fmt: skip
    stop = json.loads((root / "failure/rep0/results.json").read_text())["events"]["stop"]
    ax.axvline(stop, color=p.TEXT2, lw=0.8, ls=(0, (2, 2)), zorder=0)
    ax.text(stop + 3, 4, "node stopped", color=p.TEXT2, fontsize=8)
    ax.set_title(title, color=p.TEXT, fontsize=10, loc="left")
    ax.set_xlabel("Seconds since seeding", color=p.TEXT2)
    ax.yaxis.grid(True, color=p.GRID, lw=0.8)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(p.GRID)
    ax.tick_params(colors=p.TEXT2, labelsize=9)
axes[0].set_ylabel("Results stored (of 300)", color=p.TEXT2)
axes[1].legend(frameon=False, fontsize=9, labelcolor=p.TEXT, loc="lower right")
fig.tight_layout()
OUT.parent.mkdir(exist_ok=True)
fig.savefig(OUT)
print(f"wrote {OUT}")
