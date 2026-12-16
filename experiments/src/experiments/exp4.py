"""Experiment 4: node-failure demo (docs/design.md, "Experiment protocol"). One demo, not a sweep.

1. Seed 300 tasks to a swarm with 6 fixed replicas, spread across both agent nodes (topology
   spread constraint), owned by a Deployment.
2. At ~30% of results stored: `docker stop k3d-swarm-agent-1`.
3. Leave it down while surviving workers reclaim its pending tasks with XAUTOCLAIM and the
   swarm drains.
4. `docker start k3d-swarm-agent-1`.
5. Report lost = total_tasks - HLEN results (expected 0), dup_attempts, and time to drain
   vs one baseline run with no failure (`--config baseline`).

On the Multipass cluster (infra/multipass/env.sh) the node is a VM: `failure` is a clean
`multipass stop`, and a third config, `poweroff`, is `multipass stop --force`.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import time
from pathlib import Path

import httpx
from producer.seed import seed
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

TEAM, SWARM = "team-a", "exp4"
REPLICAS, TASKS = 6, 300
FAIL_NODE = os.environ.get("FAIL_NODE", "k3d-swarm-agent-1")
DRIVER = os.environ.get("NODE_DRIVER", "docker")  # what a node is: docker container or multipass VM
FAIL_AT = 0.30
MAX_S = 900
CONFIGS = ("failure", "baseline") + (("poweroff",) if DRIVER == "multipass" else ())


def spread_deployment() -> dict:
    """The operator's worker Deployment already spreads pods across the agent nodes."""
    d = m.worker_deployment(TEAM, SWARM, replicas=REPLICAS)
    assert d["spec"]["template"]["spec"]["topologySpreadConstraints"]
    return d


def pods_by_node() -> dict[str, int]:
    out: dict[str, int] = {}
    for p in kjson("-n", TEAM, "get", "pods", "-l", f"app={m.worker_name(SWARM)}").get("items", []):
        if p["status"].get("phase") == "Running":
            node = p["spec"].get("nodeName", "?")
            out[node] = out.get(node, 0) + 1
    return out


def start_node() -> None:
    subprocess.run([DRIVER, "start", FAIL_NODE], check=True, capture_output=True)


def stop_node(config: str) -> subprocess.Popen:
    """Returns at once, so sampling continues while the node shuts down."""
    force = ["--force"] if config == "poweroff" else []
    return subprocess.Popen(
        [DRIVER, "stop", *force, FAIL_NODE],
        stdout=subprocess.PIPE,  # not DEVNULL: multipass 1.17 can spin on it
        stderr=subprocess.STDOUT,
    )


def node_ready(name: str) -> bool:
    for c in kjson("get", "node", name).get("status", {}).get("conditions", []):
        if c["type"] == "Ready":
            return c["status"] == "True"
    return False


def wait_ready() -> None:
    deadline = time.time() + 180
    while not node_ready(FAIL_NODE):
        if time.time() > deadline:
            raise RuntimeError(f"{FAIL_NODE} not Ready")
        time.sleep(2)


def teardown(r: Redis | None = None, gw: httpx.Client | None = None) -> None:
    kubectl(
        "-n",
        TEAM,
        "delete",
        "deploy",
        m.worker_name(SWARM),
        "--ignore-not-found",
        "--wait=true",
        "--timeout=120s",
        check=False,
    )
    kubectl(
        "-n",
        TEAM,
        "delete",
        "pods",
        "-l",
        f"app={m.worker_name(SWARM)}",
        "--force",
        "--grace-period=0",
        "--ignore-not-found",
        check=False,
    )
    if r is not None:
        for k in r.scan_iter(f"as:{TEAM}:{SWARM}:*"):
            r.delete(k)
    if gw is not None:
        gw.delete(f"/admin/swarms/{TEAM}/{SWARM}")


def run_one(config: str, rep: int, out_root: Path) -> dict:
    out = out_root / "exp4" / config / f"rep{rep}"
    out.mkdir(parents=True, exist_ok=True)
    print(f"== exp4 {config} rep{rep}", flush=True)
    ensure_namespace(TEAM)
    if not node_ready(FAIL_NODE):
        start_node()
        wait_ready()
    teardown()
    set_gateway_env(BUDGET_MODE="reservation", MOCK_SEED=str(rep))

    with port_forward("redis", 6379) as rport, port_forward("gateway", 8000) as gport:
        r = Redis(port=rport, decode_responses=True)
        gw = httpx.Client(base_url=f"http://127.0.0.1:{gport}", timeout=10)
        teardown(r, gw)
        gw.put(f"/admin/swarms/{TEAM}/{SWARM}", json={"token_limit": 10**9}).raise_for_status()

        apply(spread_deployment())
        deadline = time.time() + 180
        while sum(pods_by_node().values()) < REPLICAS:
            if time.time() > deadline:
                raise RuntimeError(f"workers not running: {pods_by_node()}")
            time.sleep(1)
        placement = pods_by_node()
        print(f"   placement {placement}", flush=True)

        seed(r, TEAM, SWARM, "Summarize support ticket {i}", TASKS, max_tokens=256)
        t0 = time.time()
        events: dict[str, float] = {}
        rows = []
        stopping = None
        try:
            while True:
                t = time.time() - t0
                done = r.hlen(f"as:{TEAM}:{SWARM}:results")
                grp = r.xinfo_groups(f"as:{TEAM}:{SWARM}:tasks")[0]
                rows.append(
                    {
                        "t": round(t, 2),
                        "results": done,
                        "lag": grp.get("lag") or 0,
                        "pending": grp["pending"],
                        "dup_attempts": int(r.hget(f"as:{TEAM}:{SWARM}:meta", "dup_attempts") or 0),
                    }
                )
                if config != "baseline" and "stop" not in events and done >= FAIL_AT * TASKS:
                    stopping = stop_node(config)
                    events["stop"] = round(time.time() - t0, 2)
                    print(
                        f"   stopping {FAIL_NODE} at t={events['stop']}s ({done} results)",
                        flush=True,
                    )
                if stopping and "stopped" not in events and stopping.poll() is not None:
                    if stopping.returncode != 0:
                        raise RuntimeError(f"could not stop {FAIL_NODE}")
                    events["stopped"] = round(time.time() - t0, 2)
                if done >= TASKS:
                    events["drained"] = round(t, 2)
                    break
                if t > MAX_S:
                    break
                time.sleep(1)
        finally:
            # Always restart the node, even if the loop raised: a stopped agent node would
            # silently halve every later experiment.
            if stopping is not None:
                try:
                    stopping.wait(120)
                except subprocess.TimeoutExpired:
                    stopping.kill()
                    stopping.wait()
                start_node()
                events["start"] = round(time.time() - t0, 2)

        if config != "baseline" and (stopping is None or stopping.returncode != 0):
            raise RuntimeError(f"{FAIL_NODE} was never stopped; not recording this run")

        done = r.hlen(f"as:{TEAM}:{SWARM}:results")
        meta = r.hgetall(f"as:{TEAM}:{SWARM}:meta")
        attempts = [
            json.loads(v)["attempts"] for v in r.hgetall(f"as:{TEAM}:{SWARM}:results").values()
        ]
        summary = {
            "experiment": "exp4",
            "images": image_digests(),
            "config": config,
            "rep": rep,
            "replicas": REPLICAS,
            "placement": placement,
            "tasks_total": TASKS,
            "results_stored": done,
            "lost": TASKS - done,
            "dup_attempts": int(meta.get("dup_attempts", 0)),
            "reclaimed_tasks": sum(1 for a in attempts if a > 1),
            "events": events,
            "time_to_drain_s": events.get("drained"),
        }
        with open(out / "samples.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        (out / "results.json").write_text(json.dumps(summary, indent=1))
        print(
            f"   lost {summary['lost']}  dup_attempts {summary['dup_attempts']}  "
            f"reclaimed {summary['reclaimed_tasks']}  drained in "
            f"{summary['time_to_drain_s']}s",
            flush=True,
        )
        teardown(r, gw)
        r.close()
        gw.close()
    # Let the restarted node settle before anything else runs.
    if config != "baseline":
        wait_ready()
    return summary
