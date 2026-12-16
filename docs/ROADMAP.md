# Development Roadmap

> This is the original plan, kept for reference. Some items were dropped or changed, and the checkboxes were not kept up to date. See [RESULTS.md](RESULTS.md#limits) for what was done and what differs.

Roadmap for **Workload-Aware Orchestration for Multi-Tenant Agent Swarms on Kubernetes** (see [`project-abstract.pdf`](project-abstract.pdf)). Each phase maps to a GitHub milestone, and each item links to its issue.

```mermaid
flowchart LR
  M0["M0 – Foundations"]
  M1["M1 – Local Data Plane"]
  M2["M2 – Cluster & Observability"]
  M3["M3 – Operator & Autoscaling"]
  M4["M4 – Multi-Tenancy & Cost Control"]
  M5["M5 – Fault Tolerance"]
  M6["M6 – Experiments"]
  M7["M7 – Gang Admission (Stretch)"]
  M8["M8 – Validation & Final Report"]
  M0 --> M1 --> M2 --> M3 --> M4 --> M6
  M3 --> M5 --> M6
  M6 --> M8
  M3 -.-> M7 -.-> M8
```

Phases M4 and M5 can proceed in parallel once the operator (M3) works. M7 is a stretch goal.

## M0 – Foundations

Repo scaffolding, tooling, CI, and shared contracts between components.

**Exit criteria:** Everyone can build, lint, and test every component the same way; interfaces are agreed before coding.

- [ ] [#1](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/1) Scaffold repository layout, Python tooling, and CI
- [ ] [#2](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/2) Design doc: task/result schema, Redis key layout, and gateway API contract

## M1 – Local Data Plane

Gateway (mock LLM), worker, and Redis Streams running together under Docker Compose.

**Exit criteria:** A full swarm runs end-to-end on a laptop with `docker compose up`.

- [ ] [#3](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/3) Gateway: FastAPI service with mock LLM mode
- [ ] [#4](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/4) Worker: Redis Streams consumer-group agent loop
- [ ] [#5](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/5) Task producer CLI: seed a swarm's work queue
- [ ] [#6](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/6) Dockerfiles and Docker Compose local dev stack
- [ ] [#7](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/7) Prometheus metrics for gateway and worker

## M2 – Cluster & Observability

Three-VM k3s cluster, local registry, core services, KEDA, Prometheus/Grafana.

**Exit criteria:** A reproducible 3-node k3s cluster with registry, Redis, gateway, KEDA, and monitoring.

- [ ] [#8](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/8) Provision 3-VM k3s cluster with Multipass
- [ ] [#9](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/9) Local container registry and image build/push pipeline
- [ ] [#10](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/10) Redis with AOF persistence on a PV pinned to the control-plane node
- [ ] [#11](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/11) Gateway Deployment and Service manifests
- [ ] [#12](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/12) Install KEDA
- [ ] [#13](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/13) Prometheus + Grafana monitoring stack
- [ ] [#14](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/14) Grafana dashboard for agent swarms

## M3 – Operator & Autoscaling

AgentSwarm CRD + kopf operator that manages swarm lifecycle and KEDA scaling.

**Exit criteria:** `kubectl apply` an AgentSwarm → workers scale 0..maxAgents on queue depth → status reaches Succeeded.

- [ ] [#15](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/15) AgentSwarm CustomResourceDefinition
- [ ] [#16](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/16) Operator: reconcile AgentSwarm into worker Deployment, ScaledObject, and budget
- [ ] [#17](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/17) Operator: status reporting and phase transitions
- [ ] [#18](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/18) Operator: deletion, cleanup, RBAC, and in-cluster deployment
- [ ] [#19](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/19) KEDA Redis Streams scaler configuration

## M4 – Multi-Tenancy & Cost Control

Namespaces/quotas, gateway token-budget reservation, rate limits, BudgetExceeded.

**Exit criteria:** Teams are isolated in pods *and* LLM throughput; no swarm can overspend its token budget.

- [ ] [#20](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/20) Tenant namespaces with ResourceQuota and LimitRange
- [ ] [#21](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/21) Gateway: atomic token-budget reservation and settlement
- [ ] [#22](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/22) Operator: BudgetExceeded handling (scale swarm to zero)
- [ ] [#23](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/23) Gateway: per-team rate limits
- [ ] [#24](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/24) Gateway: selectable budget-enforcement modes for Experiment 3

## M5 – Fault Tolerance

At-least-once delivery without duplicates, XAUTOCLAIM reclaim, node-failure tuning.

**Exit criteria:** Killing a node loses no tasks and writes no duplicate results.

- [ ] [#25](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/25) Reclaim stalled tasks with XAUTOCLAIM
- [ ] [#26](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/26) Results accounting: lost, reprocessed, and duplicate tasks
- [ ] [#27](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/27) Node-failure timing configuration (default vs. tuned eviction)

## M6 – Experiments

Experiment harness and Experiments 1–4.

**Exit criteria:** Experiments 1–4 run ≥ 3× each with data exported from Prometheus.

- [ ] [#28](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/28) Experiment harness and load generator
- [ ] [#29](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/29) Experiment 1: Autoscaling (CPU HPA vs. KEDA)
- [ ] [#30](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/30) Experiment 2: Noisy neighbor
- [ ] [#31](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/31) Experiment 3: Budget enforcement
- [ ] [#32](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/32) Experiment 4: Node failure

## M7 – Gang Admission (Stretch)

Kueue gang admission and Experiment 5.

**Exit criteria:** Swarms needing all agents at once are admitted atomically (stretch).

- [ ] [#33](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/33) Kueue gang admission for swarms
- [ ] [#34](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/34) Experiment 5: Gang admission

## M8 – Validation & Final Report

Claude Haiku validation run, final dashboard, results write-up.

**Exit criteria:** Mock LLM validated against a real model; deliverables complete.

- [ ] [#35](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/35) Validate mock LLM against Claude Haiku
- [ ] [#36](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/36) Final report, results write-up, and demo

## Problem → Mechanism → Experiment traceability

| Problem | Mechanism issues | Experiment |
|---|---|---|
| Scaling | [#12](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/12), [#19](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/19) | [#29](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/29) |
| Isolation | [#20](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/20), [#23](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/23) | [#30](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/30) |
| Cost | [#21](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/21), [#22](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/22), [#24](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/24) | [#31](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/31) |
| Failure | [#4](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/4), [#10](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/10), [#25](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/25), [#26](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/26), [#27](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/27) | [#32](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/32) |
| Coordination (stretch) | [#33](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/33) | [#34](https://github.com/mvoynovich/agent-swarm-kubernetes/issues/34) |
