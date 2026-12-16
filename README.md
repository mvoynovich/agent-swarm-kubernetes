# agent-swarm-kubernetes

**Workload-Aware Orchestration for Multi-Tenant Agent Swarms on Kubernetes**

Matthew C. Voynovich · Rijul Verma — CSCI 6962 Cloud Computing & Virtualization

## Overview

As organizations run LLM agent swarms on shared infrastructure, cluster platforms built for web services run into new problems. Agents are **I/O-bound** rather than CPU-bound, they **consume costly tokens**, and they can **generate unpredictable amounts of work**.

This project builds a multi-tenant platform for running agent swarms on Kubernetes. At its center is a custom operator that manages each swarm's lifecycle. The platform:

- **scales** agents on queue depth with KEDA,
- **isolates** teams with namespaces and resource quotas,
- **enforces** per-swarm token budgets through a central LLM gateway, and
- **survives** node failures with a recoverable task queue.

Experiments on a three-VM k3s cluster measure where standard orchestration falls short for agent workloads, and which mechanisms make shared agent infrastructure reliable and keep its costs under control.

## Problems and Mechanisms

| Problem | What goes wrong today | Mechanism in this platform |
|---|---|---|
| **Scaling** | CPU-based autoscaling sees idle-looking pods while agents wait on API calls, so it scales up late or never. | KEDA's **Redis Streams scaler** sizes the worker Deployment from `0` to `maxAgents` based on consumer-group pending/lag counts. |
| **Isolation** | One team's runaway swarm starves every other team of pods and shared services. | One **namespace per team** with a `ResourceQuota` (pods, CPU, memory) and a `LimitRange`. The operator never sets replicas above `maxAgents`. The gateway applies **per-team rate limits**. |
| **Cost** | Kubernetes has no concept of token spend, so a swarm can exceed its budget before anyone notices. | A **FastAPI LLM gateway** reserves each request's `max_tokens` against the swarm's budget with an **atomic Redis counter**, then settles the actual usage. When the budget runs out, the gateway rejects calls and the operator scales the swarm to zero (`BudgetExceeded`). |
| **Failure** | A dead node can silently lose or duplicate in-flight work. | Stateless agents read through **Redis consumer groups**. A worker sends `XACK` only after it writes the result, and results are keyed by task ID. Stale tasks are reclaimed with `XAUTOCLAIM`. Redis uses **AOF persistence** on a PV. |
| **Coordination** *(stretch)* | Swarms that need all agents at once can deadlock when only partly scheduled. | **Kueue gang admission**: a swarm is admitted only when all of its agents can run at once. |

## Architecture

```
                 ┌──────────────────────────── k3s cluster (3 Multipass VMs) ───────────────────────────┐
  kubectl apply  │                                                                                      │
  AgentSwarm ───▶│  ┌──────────────┐  creates   ┌───────────────────┐   scales   ┌──────────────────┐   │
                 │  │ kopf operator│ ──────────▶│ KEDA ScaledObject │──────────▶ │ worker Deployment│   │
                 │  └──────┬───────┘            └─────────┬─────────┘            │  (0..maxAgents)  │   │
                 │         │ budget entry                 │ pending / lag        └───┬─────────┬────┘   │
                 │         ▼                              ▼                          │ LLM     │ tasks  │
                 │  ┌──────────────┐  reserve/settle ┌──────────────┐◀───────────────┘ calls   │        │
                 │  │ LLM gateway  │────────────────▶│    Redis     │◀─────────────────────────┘        │
                 │  │  (FastAPI)   │                 │ Streams + AOF│   XREADGROUP / XACK / XAUTOCLAIM  │
                 │  └──────┬───────┘                 └──────────────┘                                   │
                 │         │ mock | claude-haiku                                                        │
                 │         ▼                  Prometheus + Grafana ◀── gateway, Redis, KEDA, pod metrics│
                 └──────────────────────────────────────────────────────────────────────────────────────┘
```

### The `AgentSwarm` custom resource

Teams submit an `AgentSwarm`. The Python operator (built with [kopf](https://kopf.readthedocs.io/)) reconciles it: it creates the swarm's worker Deployment, a KEDA `ScaledObject`, and a budget entry in the gateway. It then reports progress in `.status` until the swarm finishes or is stopped.

```yaml
apiVersion: swarms.csci6962.dev/v1
kind: AgentSwarm
metadata: { name: research-a, namespace: team-a }
spec:
  goal: "Summarize 500 support tickets by root cause"
  maxAgents: 6
  tokenBudget: 200000
  model: mock            # or claude-haiku for validation runs
status:
  phase: Running         # Pending | Running | Succeeded | BudgetExceeded | Failed
  tokensUsed: 48210
  tasksDone: 131
```

### Components

| Component | Description |
|---|---|
| **Operator** | Python + kopf. Owns the `AgentSwarm` CRD lifecycle: creates the worker Deployment, KEDA ScaledObject, and gateway budget, updates status, and scales to zero on budget exhaustion. |
| **Gateway** | FastAPI service that every LLM call goes through. Handles token budget reservation and settlement, per-team rate limits, a mock LLM mode, and a Claude Haiku pass-through with a hard spending cap. Exposes Prometheus metrics. |
| **Worker** | Stateless agent process. Consumes tasks from a Redis Streams consumer group, calls the gateway, writes results keyed by task ID, then sends `XACK`. |
| **Redis** | Task streams, results, and budget counters. AOF persistence on a PV, pinned to the control-plane node. |
| **Observability** | Prometheus and Grafana, with a dashboard covering gateway, Redis, KEDA, and pod metrics. |

### Mock LLM

The gateway's mock mode returns canned responses with configurable **latency** (log-normal, median ≈ 2 s), **token counts**, **error rate**, and **provider rate limits**. Experiments are therefore free and exactly repeatable. A smaller validation run against **Claude Haiku**, with a hard spending cap in the gateway, checks that the mock behaves like a real model.

## Infrastructure

- **Cluster:** k3s on three **Multipass** VMs (Ubuntu 24.04, 2 vCPU / 2 GB each): one server node and two agent nodes, built by `infra/multipass/up.sh`. Real VMs are required because Experiment 4 stops a whole node, kernel and kubelet included. The same platform also runs on a **k3d** cluster, which is quicker to set up and is meant for development. Results from both are in the repository.
- **Images:** Agent, gateway, and operator images are built with Docker and pushed to a **local registry**. k3s runs them with containerd.
- **Local dev:** **Docker Compose** runs the worker, gateway, and Redis on one host for fast iteration.
- **Monitoring:** Prometheus and Grafana.

## Experiments

Each configuration runs at least **three times**. Results are reported as mean and spread, and raw data is exported from Prometheus.

| # | Experiment | Compared | Measures | Hypothesis |
|---|---|---|---|---|
| 1 | **Autoscaling** | CPU-based HPA vs. KEDA (two polling intervals) under steady, bursty, and mixed-size load | Median/p95 job latency, scaling reaction time, pod count over time, idle pod-minutes | HPA barely scales. KEDA tracks queue depth and scales to zero between bursts. |
| 2 | **Noisy neighbor** | Runaway swarm in team A vs. fixed workload in team B: no limits / quotas only / quotas + gateway rate limits | Team B p95 latency and throughput | Quotas protect B's pod capacity. Gateway limits are also needed to protect B's LLM throughput. |
| 3 | **Budget enforcement** | Agent self-reporting vs. post-call gateway counting vs. gateway reservation at 1, 8, and 32 concurrent agents | Tokens spent past budget | Overshoot grows with concurrency in the first two modes and stays near zero with reservation. |
| 4 | **Node failure** | `multipass stop` an agent node mid-job, reclaim on/off, default (300 s) vs. tuned eviction | Time to recovery, tasks lost, tasks reprocessed, duplicate results | With reclaim on, no tasks are lost and no duplicate results are written. Recovery time is dominated by eviction timing. |
| 5 | **Gang admission** *(stretch)* | Competing swarms on a small cluster, with vs. without Kueue | Deadlocked swarms, queue wait time, cluster utilization | — |

## Repository Layout (planned)

```
.
├── operator/          # kopf operator + AgentSwarm CRD logic
├── gateway/           # FastAPI LLM gateway (budgets, rate limits, mock LLM)
├── worker/            # stateless agent worker
├── deploy/
│   ├── crds/          # AgentSwarm CustomResourceDefinition
│   ├── base/          # gateway, Redis, operator manifests
│   ├── tenants/       # per-team namespaces, ResourceQuota, LimitRange
│   ├── keda/          # KEDA install / ScaledObject templates
│   ├── monitoring/    # Prometheus, Grafana, dashboards
│   └── kueue/         # (stretch) Kueue config
├── infra/             # k3d/ and multipass/ clusters, smoke test
├── experiments/       # load generator, experiment runners, analysis notebooks
├── docker-compose.yml # local dev stack
└── docs/              # abstract, roadmap, design notes, results
```

## Deliverables

- Public repository with manifests, operator, gateway, and worker code
- Grafana dashboard
- Experiment results and write-up

## Getting Started

### Run locally (Docker Compose)

Redis, the gateway (mock LLM) and 3 workers for the swarm `team-a/demo`:

Ports 6379 and 8000 are published on `127.0.0.1` only, and must be free. Redis keeps its data in a named volume (AOF), so finish with `down -v`. Otherwise `meta.total_tasks` survives and the next seed reports "already seeded" (exit 3).

```bash
docker compose --profile tools build
docker compose up -d --wait                        # WORKERS=8 / BUDGET_MODE=post-call to vary

# Register the swarm's budget (workers back off until it exists), then seed tasks.
curl -X PUT localhost:8000/admin/swarms/team-a/demo \
  -H 'content-type: application/json' -d '{"token_limit": 200000}'
docker compose run --rm producer --swarm team-a/demo --count 60

curl -s localhost:8000/admin/swarms/team-a/demo    # budget: used, consumed, overshoot
docker compose exec redis redis-cli HLEN as:team-a:demo:results
docker compose down -v
```

### Tests

Each component (`gateway/`, `worker/`, `producer/`, `operator/`) is a uv project. The tests need a Redis 7 on port 6390:

```bash
docker run -d --rm --name as-test-redis -p 6390:6379 redis:7.4-alpine
(cd gateway && uv run pytest -q) && (cd worker && uv run pytest -q) && (cd producer && uv run pytest -q) && (cd operator && uv run pytest -q)
```

### Cluster, live LLM and experiments

[`docs/RUNNING.md`](docs/RUNNING.md) is the full guide. It covers creating the cluster (k3d or Multipass VMs) and KEDA, running a swarm through the operator, adding a live-LLM API key safely and running the experiments. [`docs/RESULTS.md`](docs/RESULTS.md) has every result and figure. [`docs/DEMO.md`](docs/DEMO.md) is the demo script, and [`docs/demo/demo-full-vm.mp4`](docs/demo/demo-full-vm.mp4) is the recorded demo (9 min, no audio yet). [`docs/SPEAKER_NOTES.md`](docs/SPEAKER_NOTES.md) is the narration, timed to the video.

Pick a cluster. The two are interchangeable, and you choose per terminal:

```bash
infra/k3d/up.sh       && source infra/k3d/env.sh         # nodes are containers: quick
infra/multipass/up.sh && source infra/multipass/env.sh   # nodes are real VMs
infra/smoke.sh                                           # checks the selected cluster end to end
```

Then, with the same `env.sh` sourced in each terminal:

```bash
operator/run.sh                                  # in its own terminal; it logs there
kubectl apply -f examples/research-a.yaml        # in another
kubectl get agentswarms -A -w
```
