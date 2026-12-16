# Results

All four experiments were run on two clusters: **three Multipass VMs**, which are the main results, and **k3d**, where nodes are containers. Every conclusion holds on both. All runs are from 2026-12-15, US Eastern time.

| Question | Answer (VMs) |
|---|---|
| Does queue-based scaling beat CPU-based scaling for agents? | Yes. Median task latency was 32 s instead of 306 s. |
| Can a small team be protected from a noisy one? | Yes. Its p95 latency fell from 60 s to 6 s. |
| Can token budgets be enforced exactly? | Reservation never went over budget. Counting after each call overspent by 55% at 32 agents. |
| Does work survive a node failure? | Yes. Nothing was lost or duplicated in 6 VM failures. |
| Is the mock LLM a fair stand-in? | It is conservative: a longer latency tail and about 40% more tokens than a real model. |

## Setup

| | VMs | k3d |
|---|---|---|
| Nodes | 3 Ubuntu 24.04 VMs (2 CPUs, 2 GB each) | 3 containers in Docker Desktop's VM (10 CPUs, 7.7 GB shared) |
| Kubernetes | k3s v1.36.4, 1 server and 2 agents | the same |
| Repetitions | 3 per configuration | 3 per configuration; 1 for Experiment 4 |
| Data | `experiments/results-vm/` | `experiments/results/` |
| Figures | `experiments/figures-vm/` | `experiments/figures/` |

Both ran on the same 16 GB laptop, one at a time. All four experiments use the mock LLM: log-normal latency (median 2 s, σ 0.5), 200 prompt tokens and a median of 150 completion tokens. Runs are seeded by repetition number. The worker image is identical on both clusters, and the gateway image is a later build of the same source on the VMs. Values are mean ± standard deviation over the repetitions. The full protocol is in [design.md](design.md#experiment-protocol), and [RUNNING.md](RUNNING.md) explains how to reproduce everything.

## Experiment 1: autoscaling

**Queue-based scaling kept up with the bursts. CPU-based scaling never reacted to them.**

Three bursts of 120 tasks arrive 100 s apart. One setup scales on CPU (the Kubernetes HPA, 50% target), the other on queue depth (KEDA). Both can use up to 10 agents.

| | VMs: CPU | VMs: KEDA | k3d: CPU | k3d: KEDA |
|---|---|---|---|---|
| Median latency | 305.7 ± 14.7 s | **32.4 ± 0.8 s** | 272.3 ± 49.6 s | **32.4 ± 0.7 s** |
| p95 latency | 577.2 ± 14.3 s | 46.0 ± 0.3 s | 541.5 ± 47.1 s | 46.0 ± 0.2 s |
| Time to finish | 816.8 ± 8.8 s | 247.9 ± 1.2 s | 781.0 ± 50.9 s | 247.9 ± 0.8 s |
| First scale-up | never | within 1 s (the sampling interval) | 1 of 3 runs, at 30 s | 3.9 ± 2.5 s |
| Pod-minutes used | 13.6 ± 0.1 | 28.3 ± 0.1 | 13.5 ± 0.1 | 28.2 ± 0.1 |

![Experiment 1 on the VMs: queue depth and agent count over time](../experiments/figures-vm/exp1_autoscaling.png)
*VMs, repetition 0.*

![Experiment 1 on k3d: queue depth and agent count over time](../experiments/figures/exp1_autoscaling.png)
*k3d, repetition 0.*

- Agents spend their time waiting on the LLM, so their CPU stays low. It peaked at 26% on the VMs, well under the 50% target.
- The single CPU scale-up on k3d came from a startup spike, not the queue, and reversed after 44 s.
- KEDA's speed costs about twice the pod-minutes. Almost half of those are idle time between bursts, while the scale-down cooldown runs.

## Experiment 2: noisy neighbor

**A pod quota plus a per-team rate limit cut the small team's p95 latency by about 9× on the VMs.**

Both teams share a provider limited to 6 calls/s. Team A floods it with 20 agents and 3,000 tasks. Team B sends 100 tasks at 0.8/s. With limits on, team A is held to 8 pods and 3 calls/s.

| Team B | VMs: no limits | VMs: limits | k3d: no limits | k3d: limits |
|---|---|---|---|---|
| p95 latency | 60.3 ± 8.9 s | **6.4 ± 2.7 s** | 76.7 ± 2.4 s | **6.3 ± 2.6 s** |
| Median latency | 37.1 ± 13.3 s | 2.9 ± 0.6 s | 35.5 ± 9.2 s | 2.9 ± 0.5 s |
| Throughput (0.8/s arriving) | 0.53 ± 0.03 /s | 0.78 ± 0.02 /s | 0.50 ± 0.01 /s | 0.78 ± 0.02 /s |

![Experiment 2 on the VMs: team B latency and throughput](../experiments/figures-vm/exp2_noisy_neighbor.png)
*VMs.*

![Experiment 2 on k3d: team B latency and throughput](../experiments/figures/exp2_noisy_neighbor.png)
*k3d.*

- The rate limit does most of the work, because the contended resource is LLM throughput. With 8 pods, team A would still ask for about 4 calls/s, so the 3 calls/s limit is the one that binds. The two mechanisms were not tested separately.
- Without limits, the VM runs varied widely (p95 of 54, 71 and 56 s), so the gap between 60 s and 77 s is not evidence that the clusters differ.

## Experiment 3: budget enforcement

**Reserving tokens before each call never overspent. Counting them afterwards overspent more as agents were added.**

Each run has a 20,000-token budget and more work than it can pay for. The table shows spend relative to the budget; positive means overspent.

| Mode | Agents | VMs | k3d |
|---|---|---|---|
| **Reservation** | 1 | −1.3 ± 0.8% | −1.3 ± 0.8% |
| | 8 | −4.3 ± 1.3% | −4.3 ± 1.3% |
| | 32 | **−14.4 ± 3.2%** | **−14.4 ± 3.2%** |
| **Post-call counting** | 1 | +1.0 ± 0.4% | +1.0 ± 0.4% |
| | 8 | +13.9 ± 1.6% | +13.9 ± 1.6% |
| | 32 | **+54.8 ± 0.8%** | **+56.6 ± 1.5%** |
| **Agent self-reporting** | 1 | +1.0 ± 0.4% | +1.0 ± 0.4% |
| | 8 | +13.9 ± 1.6% | +13.9 ± 1.6% |
| | 32 | +56.6 ± 1.5% | +55.3 ± 1.6% |

![Experiment 3 on the VMs: spend relative to budget by mode and agent count](../experiments/figures-vm/exp3_overshoot.png)
*VMs.*

![Experiment 3 on k3d: spend relative to budget by mode and agent count](../experiments/figures/exp3_overshoot.png)
*k3d.*

- Reservation stayed under budget in all 18 runs. The cost is stopping early: about 14% of the budget is unspent at 32 agents, because each reservation assumes the longest possible answer.
- Self-reporting matches post-call counting here only because agents report immediately and honestly. With delayed or missing reports it would do worse.
- Many values are identical across clusters because the mock LLM is seeded.

## Experiment 4: node failure

**Stopping or powering off a node lost no tasks and created no duplicates. The work took about 80 s longer.**

Six agents work through 300 tasks across two nodes. At about 30% done, one node is taken away and stays down until the work finishes.

| | Time to finish | Lost | Duplicate attempts | Tasks reclaimed |
|---|---|---|---|---|
| VMs: no failure | 118.0 ± 4.1 s | 0 | 0 | 0 |
| VMs: clean stop | 197.4 ± 8.4 s | 0 | 0 | 3 in every run |
| VMs: forced power-off | 197.3 ± 9.3 s | 0 | 0 | 3 in every run |
| k3d: no failure (1 run) | 121.1 s | 0 | 0 | 0 |
| k3d: container stopped (1 run) | 204.4 s | 0 | 0 | 3 |

![Experiment 4 on both clusters: results stored over time](../experiments/figures-vm/exp4_k3d_vs_vm.png)
*Both clusters. Every run is drawn.*

![Experiment 4 on the VMs: one failure run against one normal run](../experiments/figures-vm/exp4_node_failure.png)
*VMs, repetition 0.*

![Experiment 4 on k3d: one failure run against one normal run](../experiments/figures/exp4_node_failure.png)
*k3d, repetition 0.*

- Workers acknowledge a task only after storing its result. The 3 tasks in flight on the lost node stayed unacknowledged, and surviving workers claimed them after 60 s.
- A sudden power-off cost no more than a clean shutdown, so recovery doesn't depend on the node shutting down properly.
- Most of the extra time comes from running on half the agents: the remaining 70% of the tasks finish at about half the rate.
- The abstract expected pod eviction timing to dominate recovery. It did not: surviving workers reclaimed the tasks from the queue without waiting for Kubernetes to evict the lost pods.

## Real-model validation

**The mock is close to a real model at the median and pessimistic beyond it, so the results above are a conservative case.**

The same 40 prompts went to the mock and to xAI's `grok-4.20-0309-non-reasoning`, through the same gateway.

| | Mock | grok-4.20 |
|---|---|---|
| Median latency | 2.15 s | 1.68 s |
| p95 latency | 5.63 s | 2.25 s |
| Mean completion tokens | 163 | 116 |
| Answers cut off at the token limit | 6 of 40 | 0 of 40 |
| Failed calls | 0 | 0 |

![Latency and completion-token distributions, mock and grok-4.20](../experiments/figures/live_validation.png)
*Recorded on k3d.*

A complete swarm on the real model (20 tasks, up to 4 agents) also succeeded: 20 of 20 tasks in 21 s, 6,231 tokens, $0.008. The 40-call comparison cost $0.018.

This ran on k3d only. It compares the mock with an external provider, and neither depends on what the nodes are.

## Limits

- **One laptop.** Both clusters share one machine's CPU and memory. Compare the configurations with each other; absolute times would differ on separate servers.
- **Small samples.** Three repetitions per configuration, and one for Experiment 4 on k3d.
- **Differences from the [abstract](project-abstract.pdf):**
  - the VMs have 2 GB of memory each, not 4 GB;
  - Experiment 4 did not test task reclaim switched off, or different pod eviction timings;
  - Experiment 2 did not test quotas without rate limits;
  - Experiment 1 tested only bursty load and one KEDA polling interval;
  - gang admission (Experiment 5, a stretch goal) was not built;
  - the real-model check used grok-4.20, not Claude Haiku;
  - the Prometheus and Grafana setup, including the dashboard, was not built. The gateway and workers expose metrics, but experiment data comes from the harness;
  - the operator runs outside the cluster, not as an image run by k3s;
  - teams don't get a ResourceQuota and LimitRange by default: only a pod quota was used, and only in Experiment 2.
- **The real-model check** covers one provider and 40 prompts.

## Redrawing the figures

```bash
cd experiments
(unset RESULTS_DIR FIGURES_DIR; uv run plot.py)               # experiments/figures/
RESULTS_DIR=$PWD/results-vm FIGURES_DIR=$PWD/figures-vm uv run plot.py exp1 exp2 exp3 exp4   # experiments/figures-vm/
uv run plot_vm.py                                            # the Experiment 4 comparison
```
