"""Experiment 3: budget enforcement (docs/design.md, "Experiment protocol").

3 enforcement modes x concurrency {1, 8, 32} x 3 reps. Each run:
  1. set the gateway's BUDGET_MODE (and MOCK_SEED = rep),
  2. reset the swarm's keys and register a 20,000-token budget,
  3. start a Job with N worker pods (parallelism = completions = N, no autoscaler) and wait
     until all N are ready, so every agent is already blocked on the stream,
  4. seed 500 tasks in one burst, so all N agents start together,
  5. sample once a second until every worker has exited (402) or the timeout passes,
  6. dump results and tear down.

Overshoot % = (delta as_tokens_used_total - limit) / limit, from the gateway's ground-truth
counter (not budget.used, which in self-report mode only holds what agents reported).
"""

from __future__ import annotations

import csv
import json
import re
import time
from pathlib import Path

import httpx
from producer.seed import ensure_group, seed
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

TEAM, SWARM = "team-a", "exp3"
LIMIT = 20_000
TASKS = 500
MAX_TOKENS = 256
# The protocol says 120 s, but at N=1 the budget takes ~57 calls x ~2.3 s to exhaust, so
# 120 s would cut those runs short. 300 s lets every run end by exhaustion.
TIMEOUT_S = 300
MODES = ("reservation", "post-call", "self-report")
CONCURRENCY = (1, 8, 32)
IMAGE = "swarm-registry:5000/as-worker:dev"


def job_manifest(n: int) -> dict:
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": SWARM, "namespace": TEAM},
        "spec": {
            "parallelism": n,
            "completions": n,
            "backoffLimit": 3,
            "activeDeadlineSeconds": TIMEOUT_S + 120,
            "template": {
                "metadata": {"labels": {"app": "exp3-worker", **m.ROLE_LABEL}},
                "spec": {
                    "restartPolicy": "OnFailure",
                    "securityContext": m.POD_SECURITY,
                    "terminationGracePeriodSeconds": 5,
                    # Workers on the agent nodes; Redis and the gateway own the server.
                    "affinity": {
                        "nodeAffinity": {
                            "requiredDuringSchedulingIgnoredDuringExecution": {
                                "nodeSelectorTerms": [
                                    {
                                        "matchExpressions": [
                                            {
                                                "key": "node-role.kubernetes.io/control-plane",
                                                "operator": "DoesNotExist",
                                            }
                                        ]
                                    }
                                ]
                            }
                        }
                    },
                    "containers": [
                        {
                            "name": "worker",
                            "image": IMAGE,
                            "imagePullPolicy": "Always",
                            "securityContext": m.CONTAINER_SECURITY,
                            "env": [
                                {"name": "REDIS_URL", "value": "redis://redis.swarm-system:6379/0"},
                                {
                                    "name": "GATEWAY_URL",
                                    "value": "http://gateway.swarm-system:8000",
                                },
                                {"name": "SWARM", "value": f"{TEAM}/{SWARM}"},
                                {
                                    "name": "POD_NAME",
                                    "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}},
                                },
                            ],
                            "resources": {
                                "requests": {"cpu": "25m", "memory": "48Mi"},
                                "limits": {"memory": "160Mi"},
                            },
                        }
                    ],
                },
            },
        },
    }


_TOKENS = re.compile(r"^as_tokens_used_total\{(?P<labels>[^}]*)\} (?P<v>[0-9.e+]+)$", re.M)


def tokens_used(gw: httpx.Client) -> int:
    total = 0.0
    for mt in _TOKENS.finditer(gw.get("/metrics").text):
        if f'swarm="{SWARM}"' in mt["labels"] and f'team="{TEAM}"' in mt["labels"]:
            total += float(mt["v"])
    return int(total)


def delete_job() -> None:
    kubectl(
        "-n",
        TEAM,
        "delete",
        "job",
        SWARM,
        "--ignore-not-found",
        "--wait=true",
        "--cascade=foreground",
        "--timeout=120s",
        check=False,
    )


def reset_swarm(r: Redis, gw: httpx.Client) -> None:
    for k in r.scan_iter(f"as:{TEAM}:{SWARM}:*"):
        if not k.endswith(":budget"):
            r.delete(k)
    gw.delete(f"/admin/swarms/{TEAM}/{SWARM}")


def job_status() -> dict:
    return kjson("-n", TEAM, "get", "job", SWARM).get("status", {})


def run_one(mode: str, n: int, rep: int, out_root: Path) -> dict:
    out = out_root / "exp3" / f"{mode}-{n}" / f"rep{rep}"
    out.mkdir(parents=True, exist_ok=True)
    print(f"== exp3 {mode} N={n} rep{rep}", flush=True)

    ensure_namespace(TEAM)
    delete_job()
    set_gateway_env(BUDGET_MODE=mode, MOCK_SEED=str(rep))

    with port_forward("redis", 6379) as rport, port_forward("gateway", 8000) as gport:
        r = Redis(port=rport, decode_responses=True)
        gw = httpx.Client(base_url=f"http://127.0.0.1:{gport}", timeout=10)
        assert gw.get("/healthz").json()["budget_mode"] == mode

        reset_swarm(r, gw)
        gw.put(f"/admin/swarms/{TEAM}/{SWARM}", json={"token_limit": LIMIT}).raise_for_status()
        ensure_group(r, f"as:{TEAM}:{SWARM}:tasks")
        tokens0 = tokens_used(gw)

        apply(job_manifest(n))
        deadline = time.time() + 180
        while (job_status().get("ready") or 0) < n:
            if time.time() > deadline:
                raise RuntimeError(f"only {job_status().get('ready')} of {n} workers ready")
            time.sleep(1)

        seed(r, TEAM, SWARM, "Summarize support ticket {i}", TASKS, max_tokens=MAX_TOKENS)
        t0 = time.time()
        rows = []
        while True:
            st = job_status()
            grp = r.xinfo_groups(f"as:{TEAM}:{SWARM}:tasks")[0]
            b = gw.get(f"/admin/swarms/{TEAM}/{SWARM}").json()
            rows.append(
                {
                    "t": round(time.time() - t0, 2),
                    "active": st.get("active", 0),
                    "succeeded": st.get("succeeded", 0),
                    "lag": grp.get("lag"),
                    "pending": grp["pending"],
                    "results": r.hlen(f"as:{TEAM}:{SWARM}:results"),
                    "tokens": tokens_used(gw) - tokens0,
                    "used": b["used"],
                    "reserved": b["reserved"],
                }
            )
            if (st.get("succeeded") or 0) >= n or time.time() - t0 > TIMEOUT_S:
                break
            time.sleep(1)
        elapsed = time.time() - t0

        budget = gw.get(f"/admin/swarms/{TEAM}/{SWARM}").json()
        delta = tokens_used(gw) - tokens0
        summary = {
            "experiment": "exp3",
            "images": image_digests(),
            "mode": mode,
            "concurrency": n,
            "rep": rep,
            "mock_seed": rep,
            "limit": LIMIT,
            "tasks_seeded": TASKS,
            "tokens_delta": delta,
            "overshoot_pct": round((delta - LIMIT) / LIMIT * 100, 3),
            "budget_final": budget,
            "results_stored": r.hlen(f"as:{TEAM}:{SWARM}:results"),
            "workers_exited": (job_status().get("succeeded") or 0) >= n,
            "elapsed_s": round(elapsed, 2),
        }
        with open(out / "samples.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        (out / "results.json").write_text(
            json.dumps(
                {
                    **summary,
                    "results": r.hgetall(f"as:{TEAM}:{SWARM}:results"),
                    "meta": r.hgetall(f"as:{TEAM}:{SWARM}:meta"),
                },
                indent=1,
            )
        )
        print(
            f"   overshoot {summary['overshoot_pct']:+.1f}%  tokens {delta}  "
            f"results {summary['results_stored']}  {elapsed:.0f}s",
            flush=True,
        )

        delete_job()
        reset_swarm(r, gw)
        r.close()
        gw.close()
    return summary


def configs() -> list[tuple[str, int]]:
    return [(m, n) for m in MODES for n in CONCURRENCY]
