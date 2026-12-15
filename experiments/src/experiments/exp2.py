"""Experiment 2: noisy neighbor (docs/design.md, "Experiment protocol").

Two teams share one provider whose capacity is limited (mock provider rate limit, PROVIDER_RPS).
Team A is noisy: A_AGENTS fixed workers on a deep backlog, demanding about A_AGENTS / 2 calls/s.
Team B is steady: B_AGENTS workers and B_TASKS tasks arriving at B_RATE/s.

Configurations:
  none:   no ResourceQuota, no gateway team limit.
  limits: ResourceQuota on team A (pods <= A_QUOTA_PODS) plus the gateway's per-team rate
          limit (TEAM_RPS), checked before admission.

Measures (team B): p95 task latency (finished_at - stream entry timestamp) and throughput
(tasks / time from the first enqueue to the last result). With arrivals spread over ~124 s,
throughput is capped near B_RATE and mostly reflects the drain tail, so read it together
with p95, not as an independent measure.
"""

from __future__ import annotations

import csv
import json
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx
from producer.seed import ensure_group, rate_bursts, seed, seed_shaped
from redis import Redis
from swarm_operator import manifests as m

from .cluster import (
    apply,
    ensure_namespace,
    image_digests,
    kjson,
    kubectl,
    port_forward,
    set_gateway_env,
)

TEAM_A, TEAM_B, SWARM = "team-a", "team-b", "exp2"
CONFIGS = ("none", "limits")
PROVIDER_RPS = 6  # shared provider capacity, calls/s
A_AGENTS, A_TASKS = 20, 3000  # ~10 calls/s of demand: more than the provider can serve
B_AGENTS, B_TASKS, B_RATE = 2, 100, 0.8  # ~0.8 calls/s, well under any fair share
A_QUOTA_PODS, TEAM_RPS = 8, 3
MAX_S = 600
GOAL = "Summarize support ticket {i}"


def worker_pods(team: str) -> int:
    return len(kjson("-n", team, "get", "pods", "-l", f"app={m.worker_name(SWARM)}")["items"])


def teardown(r: Redis | None = None, gw: httpx.Client | None = None) -> None:
    for team in (TEAM_A, TEAM_B):
        kubectl(
            "-n",
            team,
            "delete",
            "deploy",
            m.worker_name(SWARM),
            "--ignore-not-found",
            "--wait=true",
            "--timeout=120s",
            check=False,
        )
        kubectl("-n", team, "delete", "resourcequota", "exp2", "--ignore-not-found", check=False)
    deadline = time.time() + 120
    while time.time() < deadline and (worker_pods(TEAM_A) or worker_pods(TEAM_B)):
        time.sleep(1)
    for team in (TEAM_A, TEAM_B):
        if r is not None:
            for k in r.scan_iter(f"as:{team}:{SWARM}:*"):
                r.delete(k)
        if gw is not None:
            gw.delete(f"/admin/swarms/{team}/{SWARM}")


def quota() -> dict:
    return {
        "apiVersion": "v1",
        "kind": "ResourceQuota",
        "metadata": {"name": "exp2", "namespace": TEAM_A},
        "spec": {"hard": {"pods": str(A_QUOTA_PODS)}},
    }


def wait_pods(team: str, want: int, timeout: float = 180) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = kjson("-n", team, "get", "deploy", m.worker_name(SWARM)).get("status", {})
        if (st.get("readyReplicas") or 0) >= want:
            return
        time.sleep(1)
    raise RuntimeError(f"{team}: fewer than {want} ready workers")


def ts(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def run_one(config: str, rep: int, out_root: Path) -> dict:
    out = out_root / "exp2" / config / f"rep{rep}"
    out.mkdir(parents=True, exist_ok=True)
    print(f"== exp2 {config} rep{rep}", flush=True)
    for team in (TEAM_A, TEAM_B):
        ensure_namespace(team)
    teardown()
    set_gateway_env(
        BUDGET_MODE="reservation",
        MOCK_SEED=str(rep),
        MOCK_RATE_LIMIT_RPS=str(PROVIDER_RPS),
        TEAM_RATE_LIMIT_RPS=str(TEAM_RPS if config == "limits" else 0),
    )

    with port_forward("redis", 6379) as rport, port_forward("gateway", 8000) as gport:
        r = Redis(port=rport, decode_responses=True)
        gw = httpx.Client(base_url=f"http://127.0.0.1:{gport}", timeout=10)
        teardown(r, gw)
        for team in (TEAM_A, TEAM_B):
            gw.put(f"/admin/swarms/{team}/{SWARM}", json={"token_limit": 10**9}).raise_for_status()
        ensure_group(r, m.stream(TEAM_B, SWARM))

        try:
            if config == "limits":
                apply(quota())
            a_want = min(A_AGENTS, A_QUOTA_PODS) if config == "limits" else A_AGENTS
            apply(m.worker_deployment(TEAM_A, SWARM, replicas=A_AGENTS))
            apply(m.worker_deployment(TEAM_B, SWARM, replicas=B_AGENTS))
            wait_pods(TEAM_B, B_AGENTS)

            # Team A floods first and reaches steady state, then team B's steady stream starts.
            seed(r, TEAM_A, SWARM, GOAL, A_TASKS, max_tokens=256)
            wait_pods(TEAM_A, a_want)
            time.sleep(15)
            seeder = threading.Thread(
                target=seed_shaped,
                args=(
                    Redis(port=rport, decode_responses=True),
                    TEAM_B,
                    SWARM,
                    GOAL,
                    rate_bursts(B_TASKS, B_RATE),
                ),
                kwargs={"max_tokens": 256},
                daemon=True,
            )
            t0 = time.time()
            a_done0 = r.hlen(f"as:{TEAM_A}:{SWARM}:results")
            seeder.start()
            rows = []
            while True:
                t = time.time() - t0
                b_done = r.hlen(f"as:{TEAM_B}:{SWARM}:results")
                rows.append(
                    {
                        "t": round(t, 2),
                        "b_results": b_done,
                        "a_results": r.hlen(f"as:{TEAM_A}:{SWARM}:results"),
                        "a_pods": worker_pods(TEAM_A),
                    }
                )
                if (b_done >= B_TASKS and not seeder.is_alive()) or t > MAX_S:
                    break
                time.sleep(1)
            elapsed = time.time() - t0
            a_done = r.hlen(f"as:{TEAM_A}:{SWARM}:results") - a_done0

            enq = {
                f["task_id"]: int(eid.split("-")[0]) / 1000
                for eid, f in r.xrange(m.stream(TEAM_B, SWARM))
            }
            res = [json.loads(v) for v in r.hgetall(f"as:{TEAM_B}:{SWARM}:results").values()]
            lat = sorted(round(ts(x["finished_at"]) - enq[x["task_id"]], 3) for x in res)
            first_enq = min(enq.values())
            last_fin = max(ts(x["finished_at"]) for x in res) if res else first_enq
            b_tput = len(res) / (last_fin - first_enq) if res else 0.0
            summary = {
                "experiment": "exp2",
                "images": image_digests(),
                "config": config,
                "rep": rep,
                "mock_seed": rep,
                "provider_rps": PROVIDER_RPS,
                "team_rps": TEAM_RPS if config == "limits" else None,
                "a_quota_pods": A_QUOTA_PODS if config == "limits" else None,
                "a_agents_running": a_want,
                "b_agents": B_AGENTS,
                "b_rate": B_RATE,
                "b_tasks": B_TASKS,
                "b_results": len(res),
                "b_p50_s": lat[len(lat) // 2] if lat else None,
                "b_p95_s": lat[min(len(lat) - 1, int(0.95 * len(lat)))] if lat else None,
                "b_throughput_per_s": round(b_tput, 4),
                "a_throughput_per_s": round(a_done / elapsed, 4),
                "elapsed_s": round(elapsed, 2),
            }
            with open(out / "samples.csv", "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0]))
                w.writeheader()
                w.writerows(rows)
            (out / "results.json").write_text(
                json.dumps({**summary, "b_latencies_s": lat}, indent=1)
            )
            print(
                f"   B: {len(res)}/{B_TASKS}  p50 {summary['b_p50_s']}s  "
                f"p95 {summary['b_p95_s']}s  "
                f"tput {summary['b_throughput_per_s']}/s   A: {summary['a_throughput_per_s']}/s "
                f"with {a_want} agents",
                flush=True,
            )
        finally:
            # Always remove the quota and keys, even after a crash: a leftover pods quota on
            # team-a would silently cap every later experiment there.
            teardown(r, gw)
        r.close()
        gw.close()
    set_gateway_env()  # back to the baseline: no provider or team rate limit
    return summary
