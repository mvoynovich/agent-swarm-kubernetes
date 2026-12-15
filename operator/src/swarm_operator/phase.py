"""AgentSwarm phase rules (docs/design.md, "Phases"). Pure, so it is unit-tested."""

from __future__ import annotations

from dataclasses import dataclass

TERMINAL = frozenset({"Succeeded", "BudgetExceeded"})


@dataclass(frozen=True)
class Observed:
    total_tasks: int | None  # meta.total_tasks; None until seeding has started
    done: int  # HLEN results (ok + failed)
    exhausted: bool  # gateway budget flag (sticky)
    consumed: int
    agents: int


def decide(current: str | None, o: Observed) -> str:
    """Pending -> Running -> Succeeded | BudgetExceeded. Terminal phases never change;
    if a swarm is both done and exhausted, Succeeded wins."""
    if current in TERMINAL:
        return current
    if o.total_tasks is None:
        return "Pending"
    if o.done >= o.total_tasks:
        return "Succeeded"
    if o.exhausted:
        return "BudgetExceeded"
    return "Running"
