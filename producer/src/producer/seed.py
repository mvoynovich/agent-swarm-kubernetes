"""Seed a Swarm's stream with Tasks (docs/design.md, "Seeding").

Library: `seed(...)` is what the operator calls in-process when `spec.taskCount` is set.
CLI: `producer --swarm team/name --goal "..." --count N` for one burst, or `--bursts` /
`--rate` for shaped arrivals (the experiment harness).

Invariant for every producer: `meta.total_tasks` is written before the first XADD.
"""

from __future__ import annotations

import argparse
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from redis import Redis
from redis.exceptions import ResponseError

GROUP = "workers"
BATCH = 500


def keys(team: str, swarm: str) -> tuple[str, str]:
    return f"as:{team}:{swarm}:tasks", f"as:{team}:{swarm}:meta"


def task_id(i: int) -> str:
    return f"t-{i:06d}"


def ensure_group(r: Redis, stream: str) -> None:
    """Create the stream and consumer group at 0 (idempotent)."""
    try:
        r.xgroup_create(stream, GROUP, id="0", mkstream=True)
    except ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise


def claim_seeding(r: Redis, meta: str, total: int) -> bool:
    """Record total_tasks and seeded_at unless already seeded. True if this call claimed it."""
    now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if not r.hsetnx(meta, "total_tasks", total):
        return False
    r.hset(meta, "seeded_at", now)
    return True


def add_tasks(r: Redis, stream: str, goal: str, first: int, last: int, max_tokens: int) -> None:
    """XADD tasks first..last (1-based, inclusive), pipelined in batches."""
    for start in range(first, last + 1, BATCH):
        with r.pipeline(transaction=False) as p:
            for i in range(start, min(start + BATCH, last + 1)):
                p.xadd(
                    stream,
                    {
                        "task_id": task_id(i),
                        "prompt": goal.replace("{i}", str(i)),
                        "max_tokens": max_tokens,
                    },
                )
            p.execute()


def seed(r: Redis, team: str, swarm: str, goal: str, count: int, max_tokens: int = 256) -> bool:
    """Seed `count` tasks in one burst. Returns False if already fully seeded.

    Resumable: if an earlier seeding died after claiming `total_tasks`, the missing tail
    (XLEN + 1 .. total_tasks) is added. Exact for a single producer, because task IDs are
    sequential and XADDs are ordered.
    """
    stream, meta = keys(team, swarm)
    ensure_group(r, stream)
    if claim_seeding(r, meta, count):
        add_tasks(r, stream, goal, 1, count, max_tokens)
        return True
    total, have = int(r.hget(meta, "total_tasks")), r.xlen(stream)
    if have >= total:
        return False
    add_tasks(r, stream, goal, have + 1, total, max_tokens)
    return True


@dataclass(frozen=True)
class Burst:
    at_s: float
    count: int


def parse_bursts(spec: str) -> list[Burst]:
    """'0:120,100:120,200:120' -> bursts of 120 tasks at t=0, 100 and 200 s."""
    out = []
    for part in spec.split(","):
        at, n = part.split(":")
        out.append(Burst(float(at), int(n)))
    out.sort(key=lambda b: b.at_s)
    if not out or any(b.count < 1 or b.at_s < 0 for b in out):
        raise ValueError(f"bad --bursts spec: {spec!r}")
    return out


def seed_shaped(
    r: Redis,
    team: str,
    swarm: str,
    goal: str,
    bursts: list[Burst],
    max_tokens: int = 256,
    sleep=time.sleep,
    clock=time.monotonic,
) -> bool:
    """Seed bursts at their offsets from now. total_tasks is the sum, written up front."""
    stream, meta = keys(team, swarm)
    ensure_group(r, stream)
    if not claim_seeding(r, meta, sum(b.count for b in bursts)):
        return False
    t0 = clock()
    nxt = 1
    for b in bursts:
        wait = t0 + b.at_s - clock()
        if wait > 0:
            sleep(wait)
        add_tasks(r, stream, goal, nxt, nxt + b.count - 1, max_tokens)
        nxt += b.count
    return True


def rate_bursts(count: int, rate: float) -> list[Burst]:
    """A steady arrival rate as one-task bursts."""
    if rate <= 0:
        raise ValueError("rate must be > 0")
    return [Burst(i / rate, 1) for i in range(count)]


# Same names the gateway accepts (Kubernetes DNS-1123 labels).
_NAME = re.compile(r"[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?")
ALREADY_SEEDED = 3


def _swarm(v: str) -> tuple[str, str]:
    parts = v.split("/")
    if len(parts) != 2 or not all(_NAME.fullmatch(p) for p in parts):
        raise argparse.ArgumentTypeError("must be team/swarm, both DNS-1123 labels")
    return parts[0], parts[1]


def _bounded(kind, lo, hi=None):
    def check(v: str):
        x = kind(v)
        if x < lo or (hi is not None and x > hi) or (kind is float and x == lo):
            raise argparse.ArgumentTypeError(f"out of range: {v}")
        return x

    return check


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="producer", description=__doc__.splitlines()[0])
    ap.add_argument("--redis-url", default="redis://localhost:6379/0")
    ap.add_argument("--swarm", required=True, type=_swarm, help="team/swarm")
    ap.add_argument(
        "--goal",
        default="Summarize support ticket {i}",
        help="prompt template; {i} is the 1-based task index",
    )
    ap.add_argument("--max-tokens", type=_bounded(int, 1, 1_000_000), default=256)
    shape = ap.add_mutually_exclusive_group(required=True)
    shape.add_argument("--count", type=_bounded(int, 1), help="seed N tasks at once")
    shape.add_argument("--bursts", help="AT_S:N[,AT_S:N...], e.g. 0:120,100:120,200:120")
    ap.add_argument(
        "--rate",
        type=_bounded(float, 0.0),
        help="with --count: tasks per second instead of a burst",
    )
    ap.epilog = f"Exit codes: 0 seeded, {ALREADY_SEEDED} already seeded (nothing done), 2 usage."
    a = ap.parse_args(argv)
    if a.rate is not None and a.bursts:
        ap.error("--rate only applies with --count")

    team, swarm = a.swarm
    r = Redis.from_url(a.redis_url, decode_responses=True)
    if a.bursts:
        bursts = parse_bursts(a.bursts)
    elif a.rate is not None:
        bursts = rate_bursts(a.count, a.rate)
    else:
        bursts = [Burst(0, a.count)]
    ok = seed_shaped(r, team, swarm, a.goal, bursts, a.max_tokens)
    total = sum(b.count for b in bursts)
    print(
        f"seeded {total} tasks into {team}/{swarm}"
        if ok
        else f"{team}/{swarm} already seeded; nothing done"
    )
    return 0 if ok else ALREADY_SEEDED


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
