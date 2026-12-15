"""Experiment 1: autoscaling (docs/design.md, "Experiment protocol").

CPU HPA (minReplicas 1) vs KEDA (lag + pending, 0..maxAgents), same worker spec and the same
`behavior` block, maxAgents 10. Bursty workload: 3 bursts of 120 tasks at t = 0, 100, 200 s.
Each run lasts RUN_S seconds (or until drained, whichever is later, capped at MAX_S).

Measures (computed by plot.py from the files written here):
  - p50/p95 task latency: finished_at - enqueue time (the stream entry ID's ms timestamp)
  - scaling reaction time: first burst -> first replica increase
  - replica count over time
  - idle pod-minutes: replica-minutes while lag + pending = 0
"""

from __future__ import annotations

import csv
import json
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx
from producer.seed import Burst, ensure_group, seed_shaped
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

TEAM, SWARM = "team-a", "exp1"
ARMS = ("cpu", "keda")
MAX_AGENTS = 10
BURSTS = [Burst(0, 120), Burst(100, 120), Burst(200, 120)]
TOTAL = sum(b.count for b in BURSTS)
RUN_S, MAX_S = 300, 900  # one CPU-HPA worker needs ~750 s for 360 tasks
GOAL = "Summarize support ticket {i}"


def teardown() -> None:
    for kind in ("scaledobject", "hpa", "deployment"):
        name = m.worker_name(SWARM) if kind == "deployment" else SWARM
        kubectl(
            "-n",
            TEAM,
            "delete",
            kind,
            name,
            "--ignore-not-found",
            "--wait=true",
            "--timeout=120s",
            check=False,
        )
    # Wait for worker pods to be gone, so the next run starts from a clean slate.
    deadline = time.time() + 120
    while time.time() < deadline:
        pods = kjson("-n", TEAM, "get", "pods", "-l", f"app={m.worker_name(SWARM)}")
        if not pods.get("items"):
            return
        time.sleep(1)


def reset_keys(r: Redis, gw: httpx.Client) -> None:
    for k in r.scan_iter(f"as:{TEAM}:{SWARM}:*"):
        r.delete(k)
    gw.delete(f"/admin/swarms/{TEAM}/{SWARM}")


def deployment_replicas() -> tuple[int, int]:
    st = kjson("-n", TEAM, "get", "deploy", m.worker_name(SWARM)).get("status", {})
    return st.get("replicas", 0) or 0, st.get("readyReplicas", 0) or 0


def hpa_cpu_pct(arm: str) -> int | None:
    """CPU arm: the utilization the HPA itself observes (why it does or doesn't scale)."""
    if arm != "cpu":
        return None
    for mt in kjson("-n", TEAM, "get", "hpa", SWARM).get("status", {}).get("currentMetrics") or []:
        if mt.get("type") == "Resource":
            return mt["resource"]["current"].get("averageUtilization")
    return None


def wait_steady(arm: str) -> None:
    """KEDA arm idles at 0 replicas; the CPU arm at 1 ready replica."""
    want = 0 if arm == "keda" else 1
    deadline = time.time() + 180
    while time.time() < deadline:
        spec, ready = deployment_replicas()
        if spec == want and ready == want:
            return
        time.sleep(1)
    raise RuntimeError(f"{arm}: deployment did not settle at {want} replicas")


def enqueue_ms(r: Redis) -> dict[str, int]:
    """task_id -> enqueue time (ms) from each stream entry's ID."""
    out = {}
    for entry_id, f in r.xrange(f"as:{TEAM}:{SWARM}:tasks"):
        out[f["task_id"]] = int(entry_id.split("-")[0])
    return out


def run_one(arm: str, rep: int, out_root: Path) -> dict:
    out = out_root / "exp1" / arm / f"rep{rep}"
    out.mkdir(parents=True, exist_ok=True)
    print(f"== exp1 {arm} rep{rep}", flush=True)

    ensure_namespace(TEAM)
    teardown()
    set_gateway_env(BUDGET_MODE="reservation", MOCK_SEED=str(rep))

    with port_forward("redis", 6379) as rport, port_forward("gateway", 8000) as gport:
        r = Redis(port=rport, decode_responses=True)
        gw = httpx.Client(base_url=f"http://127.0.0.1:{gport}", timeout=10)
        reset_keys(r, gw)
        gw.put(f"/admin/swarms/{TEAM}/{SWARM}", json={"token_limit": 10**9}).raise_for_status()
        ensure_group(r, m.stream(TEAM, SWARM))

        apply(m.worker_deployment(TEAM, SWARM, replicas=0 if arm == "keda" else 1))
        apply(
            m.scaled_object(TEAM, SWARM, MAX_AGENTS)
            if arm == "keda"
            else m.cpu_hpa(TEAM, SWARM, MAX_AGENTS)
        )
        wait_steady(arm)

        seeder = threading.Thread(
            target=seed_shaped,
            args=(Redis(port=rport, decode_responses=True), TEAM, SWARM, GOAL, BURSTS),
            kwargs={"max_tokens": 256},
            daemon=True,
        )
        t0_wall = time.time()
        seeder.start()
        rows = []
        while True:
            t = time.time() - t0_wall
            spec, ready = deployment_replicas()
            grp = r.xinfo_groups(m.stream(TEAM, SWARM))[0]
            done = r.hlen(f"as:{TEAM}:{SWARM}:results")
            rows.append(
                {
                    "t": round(t, 2),
                    "replicas": spec,
                    "ready": ready,
                    "lag": grp.get("lag") or 0,
                    "pending": grp["pending"],
                    "results": done,
                    "hpa_cpu_pct": hpa_cpu_pct(arm),
                }
            )
            drained = done >= TOTAL and not seeder.is_alive()
            if (t >= RUN_S and drained) or t >= MAX_S:
                break
            time.sleep(1)

        enq = enqueue_ms(r)
        results = {k: json.loads(v) for k, v in r.hgetall(f"as:{TEAM}:{SWARM}:results").items()}
        latencies = []
        for tid, res in results.items():
            fin = datetime.fromisoformat(res["finished_at"].replace("Z", "+00:00")).timestamp()
            latencies.append(round(fin - enq[tid] / 1000, 3))
        summary = {
            "experiment": "exp1",
            "images": image_digests(),
            "arm": arm,
            "rep": rep,
            "mock_seed": rep,
            "max_agents": MAX_AGENTS,
            "bursts": [[b.at_s, b.count] for b in BURSTS],
            "t0_epoch": t0_wall,
            "tasks_total": TOTAL,
            "results_stored": len(results),
            "elapsed_s": rows[-1]["t"],
        }
        with open(out / "samples.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        (out / "results.json").write_text(
            json.dumps(
                {
                    **summary,
                    "latencies_s": sorted(latencies),
                    "meta": r.hgetall(f"as:{TEAM}:{SWARM}:meta"),
                },
                indent=1,
            )
        )
        lat = sorted(latencies)
        p = (lambda q: lat[min(len(lat) - 1, int(q * len(lat)))]) if lat else (lambda q: None)
        print(
            f"   results {len(results)}/{TOTAL}  p50 {p(0.5)}s  p95 {p(0.95)}s  "
            f"max replicas {max(x['replicas'] for x in rows)}",
            flush=True,
        )

        teardown()
        reset_keys(r, gw)
        r.close()
        gw.close()
    return summary
