# agent-swarm-kubernetes

**Workload-Aware Orchestration for Multi-Tenant Agent Swarms on Kubernetes**

Matthew C. Voynovich · Rijul Verma — CSCI 6962 Cloud Computing & Virtualization

## Overview

As organizations run LLM agent swarms on shared infrastructure, cluster platforms built for web services run into new problems. Agents are **I/O-bound** rather than CPU-bound, they **consume costly tokens**, and they can **generate unpredictable amounts of work**.

This project builds a multi-tenant platform for running agent swarms on Kubernetes. At its center is a custom operator that manages each swarm's lifecycle. The platform:

- **scales** agents on queue depth with KEDA,
- **isolates** teams with namespaces, pod quotas and per-team rate limits,
- **enforces** per-swarm token budgets through a central LLM gateway, and
- **survives** node failures with a recoverable task queue.

Four experiments on a three-VM k3s cluster measure where standard orchestration falls short for agent workloads, and how well each mechanism works:

- **Scaling on the queue** cut median task latency from 306 s to 32 s, compared with CPU-based autoscaling.
- **Reserving tokens before each call** never went over budget. Counting them afterwards overspent by 55% with 32 agents.
- **A pod quota and a rate limit** cut a small team's p95 latency from 60 s to 6 s beside a noisy team.
- **Six node failures** lost no tasks and stored no duplicate results.

| Start here | |
|---|---|
| [Results](docs/RESULTS.md) | every result and figure, with limits |
| [Running it](docs/RUNNING.md) | set up either cluster, run swarms and experiments |
| [Demo video](docs/demo/demo-full-vm.mp4) | 9 minutes, no audio; narration in the [speaker notes](docs/SPEAKER_NOTES.md) |
| [Design](docs/design.md) | data layout, APIs, budget rules and experiment protocol |

## Problems and Mechanisms

| Problem | What goes wrong today | Mechanism in this platform |
|---|---|---|
| **Scaling** | CPU-based autoscaling sees idle-looking pods while agents wait on API calls, so it scales up late or never. | KEDA's **Redis Streams scaler** sizes the worker Deployment from `0` to `maxAgents` based on consumer-group pending/lag counts. |
| **Isolation** | One team's runaway swarm starves every other team of pods and shared services. | One **namespace per team**, with a **NetworkPolicy** around Redis and the gateway. A `ResourceQuota` caps a team's pods, and the gateway can apply a **per-team rate limit**. Both limits are optional settings; Experiment 2 turns them on. The operator never sets replicas above `maxAgents`. |
| **Cost** | Kubernetes has no concept of token spend, so a swarm can exceed its budget before anyone notices. | A **FastAPI LLM gateway** reserves the most each request could use (prompt estimate plus `max_tokens`) against the swarm's budget with an **atomic Redis counter**, then settles the actual usage. When the budget runs out, the gateway rejects calls and the operator scales the swarm to zero (`BudgetExceeded`). |
| **Failure** | A dead node can silently lose or duplicate in-flight work. | Stateless agents read through **Redis consumer groups**. A worker sends `XACK` only after it writes the result, and results are keyed by task ID. Stale tasks are reclaimed with `XAUTOCLAIM`. Redis uses **AOF persistence** on a PV. |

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
                 │         │                                                                            │
                 │         ▼  mock LLM (built in) or a live provider                                    │
                 └──────────────────────────────────────────────────────────────────────────────────────┘
```

The operator process itself runs outside the cluster and reaches Redis and the gateway through port-forwards. Everything else in the box runs inside it.

### The `AgentSwarm` custom resource

Teams submit an `AgentSwarm`. The Python operator (built with [kopf](https://kopf.readthedocs.io/)) reconciles it: it creates the swarm's worker Deployment, a KEDA `ScaledObject`, and a budget entry in the gateway. It then reports progress in `.status` until the swarm finishes or is stopped.

```yaml
apiVersion: swarms.csci6962.dev/v1
kind: AgentSwarm
metadata: { name: research-a, namespace: team-a }
spec:
  goal: "Summarize support ticket {i}"   # prompt template; {i} is the task number
  taskCount: 100
  maxTokensPerTask: 256
  maxAgents: 10
  tokenBudget: 50000
  llm: mock              # mock | live
status:                  # written by the operator
  phase: Running         # Pending | Running | Succeeded | BudgetExceeded
  tasksTotal: 100
  tasksDone: 54
  tokensUsed: 19876
  agents: 10
```

### Components

| Component | Description |
|---|---|
| **Operator** | Python + kopf. Owns the `AgentSwarm` lifecycle: creates the worker Deployment, KEDA ScaledObject and gateway budget, seeds the tasks, updates status, and scales to zero when the swarm finishes or runs out of budget. It runs outside the cluster (`operator/run.sh`). |
| **Gateway** | FastAPI service that every LLM call goes through. Handles token budget reservation and settlement, per-team rate limits, the mock LLM, and live providers (OpenAI, xAI or Anthropic) under a hard spending cap. |
| **Worker** | Stateless agent process. Consumes tasks from a Redis Streams consumer group, calls the gateway, writes results keyed by task ID, then sends `XACK`. |
| **Redis** | Task streams, results, and budget counters. AOF persistence on a PV, pinned to the control-plane node. |
| **Producer** | Puts a swarm's tasks on its queue. The operator uses it as a library, and it also runs on its own. |

### Mock LLM

The gateway's mock mode returns canned responses with configurable **latency** (log-normal, median 2 s), **token counts**, **error rate** and **provider rate limit**. Runs are seeded, so experiments are free and repeatable. A 40-prompt comparison with a real model, xAI's `grok-4.20`, showed that the mock is a conservative stand-in: it has a longer latency tail and writes about 40% more tokens.

## Infrastructure

- **Cluster:** k3s on three **Multipass** VMs (Ubuntu 24.04, 2 vCPU / 2 GB each): one server node and two agent nodes, built by `infra/multipass/up.sh`. Real VMs are required because Experiment 4 stops a whole node, kernel and kubelet included. The same platform also runs on a **k3d** cluster, which is quicker to set up and is meant for development. Results from both are in the repository.
- **Images:** The worker, gateway and producer images are built with Docker and pushed to a **local registry**. k3s runs them with containerd.
- **Local dev:** **Docker Compose** runs the worker, gateway, and Redis on one host for fast iteration.

## Experiments

All four ran on both clusters and led to the same conclusions. These are the VM results, with three runs per configuration. The experiment harness samples the cluster and stores the raw data in the repository.

| # | Experiment | Compared | Result |
|---|---|---|---|
| 1 | **Autoscaling** | CPU-based HPA vs. KEDA, under bursts of tasks | Median latency 306 s vs. **32 s**. The HPA never scaled up. KEDA used about twice the pod-minutes. |
| 2 | **Noisy neighbor** | No limits vs. a pod quota plus a per-team rate limit | The small team's p95 latency fell from 60 s to **6 s**. |
| 3 | **Budget enforcement** | Agent self-reporting vs. counting after each call vs. reservation, at 1, 8 and 32 agents | At 32 agents, the first two overspent by about 55%. Reservation **never overspent**, and stopped about 14% early. |
| 4 | **Node failure** | No failure vs. a clean VM stop vs. a forced power-off | **No tasks lost and no duplicate results** in 6 failures. Work took 197 s instead of 118 s. |

[`docs/RESULTS.md`](docs/RESULTS.md) has the figures, the k3d results, the limits of the evidence, and what changed from the [original abstract](docs/project-abstract.pdf).

## Repository Layout

```
.
├── operator/          # kopf operator for AgentSwarm
├── gateway/           # FastAPI LLM gateway (budgets, rate limits, mock and live LLMs)
├── worker/            # stateless agent worker
├── producer/          # puts tasks on a swarm's queue
├── deploy/            # AgentSwarm CRD, Redis, gateway and NetworkPolicy manifests
├── infra/             # k3d/ and multipass/ clusters, smoke test
├── examples/          # AgentSwarms used in the demo
├── experiments/       # harness, raw results, figures and plotting scripts
├── docker-compose.yml # local dev stack
├── GLOSSARY.md        # project terms
└── docs/              # results, run guide, design, demo and abstract
```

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
