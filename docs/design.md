# Design: shared contract

The contract that the producer, worker, gateway and operator all build against. Terms follow [`GLOSSARY.md`](../GLOSSARY.md). Decided in wayfinder ticket #38 (map #37).

## Redis key layout

All keys share the prefix `as:`. `{team}` is the team's namespace and `{swarm}` is the AgentSwarm name.

| Key | Type | Contents | Writer |
|---|---|---|---|
| `as:{team}:{swarm}:tasks` | stream | one entry per task (below); consumer group `workers` | producer |
| `as:{team}:{swarm}:results` | hash | `task_id` → result JSON | worker (`HSETNX`) |
| `as:{team}:{swarm}:meta` | hash | `total_tasks`, `seeded_at`, `dup_attempts` | producer, worker |
| `as:{team}:{swarm}:budget` | hash | `limit`, `reserved`, `used`, `consumed`, `exhausted` (see [Budget enforcement](#budget-enforcement)) | gateway only |
| `as:team:{team}:rl` | rate-limit bucket | per-team rate limit | gateway only. Not used: the bucket is in-process (`TEAM_RATE_LIMIT_RPS`), since the gateway is a single replica. |
| `as:global:spend` | counter | live-provider spend in micro-USD against the spend cap | gateway only |

- One stream per swarm, with a single consumer group `workers`. Each worker pod is one consumer, named after its pod.
- Streams are not trimmed.

## Task message (stream entry)

| Field | Example | Notes |
|---|---|---|
| `task_id` | `t-000001` | set by the producer, sequential, deterministic across runs |
| `prompt` | text | |
| `max_tokens` | `256` | completion ceiling sent to the gateway |

The team and swarm are implied by the stream key. There is no attempt field: the delivery count from `XPENDING` is the attempt counter.

## Result (value in the `results` hash)

```json
{"task_id": "t-000001", "status": "ok", "output": "...",
 "prompt_tokens": 120, "completion_tokens": 230,
 "worker": "research-a-worker-7f9c-abcde", "attempts": 1,
 "finished_at": "2026-12-15T10:00:00Z"}
```

`status` is `ok` or `failed`. `failed` is used only for poison tasks. Token counts are the ones the gateway reported back to the worker.

## Worker loop

1. **Reclaim first:** `XAUTOCLAIM <stream> workers <me> MIN_IDLE_MS 0-0 COUNT 1` (env `MIN_IDLE_MS`, default 60000). If nothing is reclaimed, `XREADGROUP GROUP workers <me> COUNT 1 BLOCK ... STREAMS <stream> >`.
2. **Poison check:** if the entry's delivery count is over `MAX_DELIVERIES` (default 5), write a `failed` result, `XACK`, and continue.
3. Call the gateway (below).
4. **Idempotent write:** `HSETNX results task_id <json>`. If it returns 0, `HINCRBY meta dup_attempts 1`. Either way, then `XACK`.

`XACK` happens only after the result is written, so delivery is at-least-once, and exactly one result is stored per task.

**Configuration (env):** `REDIS_URL`, `GATEWAY_URL` (base URL without `/v1`), `SWARM` (`team/swarm`; the stream is `as:{team}:{swarm}:tasks`), `POD_NAME` (consumer name), `MIN_IDLE_MS` (60000), `MAX_DELIVERIES` (5), `METRICS_PORT` (9000). The worker creates the consumer group idempotently at `0` on start.

**Gateway errors, in the worker:** 429 and 404, plus gateway unreachable: back off and retry the same task in-process. 502: leave it un-acked and move on (it is reclaimed). 402 and 503: stop and exit 0. 400: exit non-zero. On SIGTERM the worker finishes the current task and exits.

Accounting for Experiment 4: lost = `total_tasks − HLEN results` once the swarm has drained. Reprocessed = `dup_attempts`.

## Gateway HTTP API

The gateway exposes an OpenAI-compatible API, so the worker uses the plain `openai` SDK with `base_url` pointed at the gateway. The gateway forwards to the mock or to a live provider (OpenAI, xAI or Anthropic).

- `POST /v1/chat/completions`, with header `X-Swarm: {team}/{swarm}`. The team is derived from the swarm.
- Admin API, used by the operator (the gateway is the only writer of budget keys):
  - `PUT /admin/swarms/{team}/{swarm}` with body `{"token_limit": N}`: create or replace the budget
  - `GET /admin/swarms/{team}/{swarm}`: returns `{limit, reserved, used, consumed, remaining, overshoot, exhausted}`
  - `DELETE /admin/swarms/{team}/{swarm}`
- `GET /healthz`, `GET /metrics`
- Team and swarm names must be DNS-1123 labels (`^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$`), so they can't collide inside `as:{team}:{swarm}:*` keys.
- The admin API shares the port with `/v1` and has no authentication. Accepted for the deadline: tenant pods are trusted. The post-deadline fix is a separate admin port plus a NetworkPolicy that only lets the operator reach it.

### Cluster hardening (in place)

- **Pod security.** `swarm-system` enforces the *restricted* Pod Security Standard. Every pod, including Redis, the gateway, the operator's workers and the Experiment Jobs, runs:
  - as non-root (uid 10001; Redis as its own uid 999);
  - with no privilege escalation and all capabilities dropped;
  - with a read-only root filesystem and the default seccomp profile.
- **NetworkPolicy `platform-ingress` in `swarm-system`.** Redis and the gateway accept traffic only from:
  - pods in `swarm-system`;
  - pods labelled `swarms.csci6962.dev/role=worker` in namespaces labelled `swarms.csci6962.dev/tenant=true`. Only admins can set namespace labels, and the harness sets this one;
  - the `keda` namespace, on Redis only, for the stream-lag scaler.

  `kubectl port-forward`, which the operator and harness use, is not affected. A new pod can be refused for its first seconds, until k3s's policy controller admits its IP, so the worker retries its first Redis connection for up to 30 s.
- **Redis memory.** `maxmemory 400mb` with `noeviction`, below the 512 Mi limit. When full, Redis refuses writes instead of being OOM-killed or evicting keys.
- **Reproducibility.** Every experiment's `results.json` records `images`: the gateway's running image digest and the worker tag's registry digest.
- **Tenant namespaces:** label each one with `swarms.csci6962.dev/tenant=true` and `pod-security.kubernetes.io/enforce=restricted`. The harness does this through `ensure_namespace`. Without the tenant label, workers can't reach Redis and crash-loop after their 30 s retry.
- **Metrics access:** the policy also lets a `monitoring` namespace scrape the gateway, for anyone who adds Prometheus. None is installed.
- **Results were rerun after the hardening (2026-12-15).** Every committed Exp 1–4 result comes from the hardened cluster. The pre-hardening results are in git history at `960baea`. No conclusion changed:

  | Measure | Before | After |
  |---|---|---|
  | Exp 1, KEDA p50 / p95 | 32.1 / 45.8 s | 32.4 / 46.0 s |
  | Exp 1, KEDA reaction | 5.7 ± 0.6 s | 3.9 ± 2.5 s |
  | Exp 1, CPU HPA p50 / p95 | 301.7 / 570.8 s | 272.3 / 541.5 s (see the CPU-arm note under Experiment 1) |
  | Exp 2, team B p95, no limits / limits | 71.4 / 6.3 s | 76.7 / 6.3 s |
  | Exp 3, post-call overshoot at 8 / 32 agents | +13.9 / +56.6 % | +13.9 / +56.6 % |
  | Exp 3, reservation at 32 agents | −15.0 % | −14.4 % |
  | Exp 4, lost / duplicate / reclaimed, drain time | 0 / 0 / 3, 203 s | 0 / 0 / 3, 204 s |

  Most Exp 3 runs are identical because the mock is seeded per rep. Hardening did not change KEDA's reaction time (the scaling decision) or task latency. `reaction_s` stops at the scaling decision, so it cannot see the policy controller's admission delay for a new pod; latency, which would include that delay, is unchanged.
- **Results on real VMs (2026-12-15).** Exps 1–4 were also run on three Multipass VMs (`infra/multipass/`) with the same k3s version, manifests and worker image. The gateway image is a later build of the same source. k3d results are in `experiments/results/`, VM results in `experiments/results-vm/`. No conclusion changed:

  | Measure (3 reps unless noted) | k3d | Multipass VMs |
  |---|---|---|
  | Exp 1, KEDA p50 / p95 | 32.4 / 46.0 s | 32.4 / 46.0 s |
  | Exp 1, CPU HPA p50 / p95 | 272.3 / 541.5 s | 305.7 / 577.2 s |
  | Exp 1, CPU HPA runs that scaled | 1 of 3 (startup spike) | 0 of 3 (CPU peaked at 26 %) |
  | Exp 2, team B p95, no limits | 76.7 ± 2.4 s | 60.3 ± 8.9 s |
  | Exp 2, team B p95, limits | 6.3 ± 2.6 s | 6.4 ± 2.7 s |
  | Exp 3, post-call overshoot at 8 / 32 agents | +13.9 / +56.6 % | +13.9 / +54.8 % |
  | Exp 3, reservation at 32 agents | −14.4 % | −14.4 % |
  | Exp 4, no failure, drain | 121 s (1 run) | 118 ± 4 s |
  | Exp 4, node stopped, drain | 204 s (1 run) | 197 ± 8 s |
  | Exp 4, node powered off, drain | not run | 197 ± 9 s |
  | Exp 4, lost / duplicate / reclaimed | 0 / 0 / 3 | 0 / 0 / 3 in every failure run |

  The live-LLM validation ran on k3d only. It compares the mock with a real provider, which does not depend on the nodes.
- **Known limit:** the recorded worker digest is the registry tag's digest when the run is written, not what each pod pulled. Runs after 2026-12-15 record it as `swarm-registry:5000/as-worker@sha256:…`; the committed reruns predate that and hold a bare `sha256:…`.
- **Still deferred:** admin API authentication (above), a Redis password, RBAC on who may create AgentSwarms, and running the operator in-cluster under a minimal ServiceAccount.

### Errors

Errors use an OpenAI-style body, `{"error": {"code": "...", "message": "..."}}`.

| Status | `code` | Worker behaviour |
|---|---|---|
| 402 | `budget_exhausted` | stop pulling; exit 0 |
| 429 | `rate_limited` (with `Retry-After`) | back off; no `XACK` |
| 503 | `spend_cap_reached` | stop pulling; exit 0 |
| 502 | `provider_error` | no `XACK`; the task is reclaimed later |
| 404 | `unknown_swarm` | the operator has not registered the budget yet: back off and retry; no `XACK` |
| 400 | `bad_swarm`, `bad_request`, `live_unavailable` | a bug or misconfiguration: log it and exit non-zero; no `XACK` |

## Metrics

- Every gateway and worker metric is prefixed `as_` and carries `team` and `swarm` labels. Gateway metrics also carry `provider`.
- Full list (decided in #43):

| Metric | Source | Type | Extra labels | Meaning |
|---|---|---|---|---|
| `as_requests_total` | gateway | counter | `code` | requests by HTTP status |
| `as_tokens_used_total` | gateway | counter | `kind=prompt\|completion` | tokens the provider or mock actually returned, in every budget mode. This is the ground truth for Experiment 3 |
| `as_budget_remaining` | gateway | gauge | | `limit − reserved − used` |
| `as_budget_overshoot_tokens` | gateway | gauge | | `max(0, consumed − limit)` (#41) |
| `as_llm_latency_seconds` | gateway | histogram | | upstream call latency |
| `as_tasks_total` | worker | counter | `status=ok\|failed` | results stored |
| `as_task_latency_seconds` | worker | histogram | | per-task wall time inside the worker |
| `as_dup_attempts_total` | worker | counter | | **Duplicate attempts** |

The gateway's token counter is the ground truth for Experiment 3. No Prometheus or Grafana setup is included. Experiment results are computed by the harness (below), not exported from Prometheus.

## Experiment protocol

Decided in #43. The deadline is Wednesday 2026-12-16, so the protocol is the simplest one that still gives a credible result.

### Common to all experiments

- **Mock only.** Experiments never call a live provider. The live validation run is a separate piece of work.
- **Mock profile:**
  - latency log-normal, median 2 s, σ 0.5;
  - 200 prompt tokens per task;
  - completion tokens log-normal, median 150, capped at `max_tokens` = 256;
  - error rate 0, provider rate limit off.
  - Each **Run** records its RNG seed.
- **Harness:** `experiments/run.py <exp> <config> --rep N`.
  1. Applies the configuration.
  2. Seeds the tasks.
  3. Samples once a second to `samples.csv`: Deployment replicas, `XINFO GROUPS` lag and pending, and the gateway's `/metrics` counters.
  4. Waits until the swarm is **Drained** (lag + pending = 0 and `HLEN results` = `total_tasks`), every worker has exited, or the timeout passes.
  5. Dumps the `results` and `meta` hashes to `results.json`.
  6. Tears down.
  - Output goes to `experiments/results/<exp>/<config>/rep<N>/`.
- **Figures:** `experiments/plot.py` draws every figure from those directories. There is no notebook.
- **Prometheus and Grafana** were dropped from the plan. The harness collects all experiment data.
- **Task latency** = `finished_at` − enqueue time. The enqueue time is the millisecond timestamp in the task's stream entry ID, so the task schema doesn't change.
- **Repetitions:** 3 runs per configuration, reported as mean ± sd.

### Experiment 1: autoscaling

- **Configurations:** CPU HPA (`autoscaling/v2`, `minReplicas` 1) vs. KEDA (`lagCount` + `pendingEntriesCount`, pollingInterval 5, cooldown 60). Both arms use the same `behavior` block (scale-down stabilisation 30 s) and `maxAgents` 10.
- **How the arms are built:** the harness creates the worker Deployment plus either the KEDA ScaledObject or the CPU HPA directly, using the operator's manifest builders. So both arms run the same worker spec and the same `behavior` block, and the AgentSwarm spec needs no autoscaler field.
- **Workload:** bursty. 3 bursts of 120 tasks at t = 0, 100 and 200 s. A run lasts about 5 minutes, or until drained.
- **Measures:**
  - p50 and p95 task latency;
  - scaling reaction time: from the first burst to the first replica increase;
  - replica count over time;
  - idle pod-minutes: replica-minutes while lag + pending = 0.
- **Figure:** two panels sharing the time axis, from rep 0: queue depth (lag + pending) above, replica count below, for both arms. A table gives latency, reaction time, idle and total pod-minutes, and time to last result as mean ± sd. Total pod-minutes is the cost comparison. Idle pod-minutes alone favour an arm whose queue never empties. Pod-minutes are integrated over each run's sampling window, which ends at about 300 s for KEDA (1 pod still in cooldown) and at drain, about 810 s, for CPU.
- **CPU-arm start state:** the HPA has no CPU reading for its first 30–50 s, because metrics-server needs a scrape after pod start, so it cannot scale during that window. In the post-hardening reruns (rep 2), the HPA's first reading came from worker startup and was 102%, against the 50% target. The HPA scaled 1 → 3 at 30 s and fell back to 1 at 74 s, after the readings had dropped to single digits. It never scaled with the queue. That brief scale-up is why the CPU arm's mean p50 dropped from 302 s to 272 s, and its sd grew. The plot table now reports how many reps scaled ("1/3") next to the reaction time. Apart from that startup reading, utilization never went above 18% in any rerun.

### Experiment 3: budget enforcement

- **Configurations:** 3 enforcement modes (#41) × concurrency {1, 8, 32}. Concurrency is a fixed replica count with no autoscaler. If 32 pods don't fit beside monitoring, the grid falls back to {1, 4, 16}, and the report says so. That makes 27 runs.
- **Workload:** budget 20,000 tokens, 500 tasks seeded, so every run exhausts the budget. A run ends when every worker has exited or after **300 s**. The original 120 s cut N=1 runs short: about 57 calls at about 2 s each.
- **Reading the results:** the figure plots *spend relative to budget*, `(consumed − limit) / limit`, which is negative when reservation stops early. *Overshoot* in the glossary sense is `max(0, ·)` of that value. Self-report matching post-call exactly holds only under these conditions: reports go out after every task, synchronously, before the next task; report lag is milliseconds against about 2 s calls; admission is identical; and the mock is seeded per task. With batched or delayed reports, self-report would overshoot more.
- **How N agents start together:** the workers run as a Kubernetes Job (`parallelism = completions = N`), so "every worker has exited" is observable. A Deployment would restart workers that exit 0 on a 402. The harness waits until all N pods are ready and blocked on the stream, then seeds all 500 tasks in one burst. Otherwise the first pods to start would spend the budget before the others arrive.
- **Measure:** **Overshoot** % = (Δ`as_tokens_used_total` − limit) / limit. It is not computed from `budget.used`, because in self-reporting mode that field only holds what the agents report.
- **Figure:** overshoot % against concurrency, one line per mode, with error bars from the 3 runs.

### Experiment 2: noisy neighbor (conditional)

- **Gate:** runs only if Experiments 1 and 3 have their data committed by Tuesday 2026-12-15 at 18:00. Otherwise it moves to Out of scope.
- **Configurations:** no limits vs. quotas plus gateway rate limits. 3 runs each.
- **Setup:**
  - **Shared provider:** the mock provider is rate-limited to 6 calls/s (`MOCK_RATE_LIMIT_RPS`), shared by all teams. That is the contended resource.
  - **Team A (noisy):** 20 fixed workers on a 3,000-task backlog, demanding about 10 calls/s.
  - **Team B:** 2 workers and 100 tasks arriving at 0.8/s. Its stream starts after team A has reached steady state.
  - **"Limits" arm:**
    - a ResourceQuota on `team-a` with `pods: 8`;
    - the gateway's per-team limit of 3 calls/s (`TEAM_RATE_LIMIT_RPS`), checked before budget admission, so a refused call reserves nothing. Workers back off on its 429.
  - Harness: `experiments/src/experiments/exp2.py`.
- **Measures:** team B's p95 task latency and throughput.
- **Figure:** one bar chart in two panels (p95 latency, throughput with the arrival rate marked), since the two measures have different units.
- **Reading the results:** team B's arrivals span about 124 s, so its throughput is capped near the arrival rate and mostly reflects the drain tail. Read it together with p95. The "limits" arm doesn't separate the two mechanisms. With `pods: 8`, team A still demands about 4 calls/s, so the **gateway's 3 calls/s team limit is the one that binds**. The quota alone would leave team A at about 4 of the provider's 6 calls/s. That ablation is out of scope.

### Experiment 4: node-failure demo

A single demo, not a sweep.

1. Seed 300 tasks to a swarm with 6 fixed replicas, spread across both agent nodes by a topology spread constraint. The workers are owned by a Deployment.
2. At about 30% of results stored, run `docker stop k3d-swarm-agent-1`. On the VMs: `multipass stop swarm-agent-1`, or with `--force` for the `poweroff` config.
3. Leave the node down while surviving workers reclaim its pending tasks with `XAUTOCLAIM` and the swarm drains.
4. Run `docker start k3d-swarm-agent-1`.
5. Report:
   - lost = `total_tasks − HLEN results` (expected 0);
   - `dup_attempts`;
   - time to drain compared with one baseline run with no failure.
- **Figure:** results stored over time, with the stop and start marked.

### Live-LLM validation (#35)

This checks whether the mock behaves like a real model. The model is xAI `grok-4.20-0309-non-reasoning`, run on 2026-12-15 with `uv run run.py live` (steps in `docs/RUNNING.md`). Nothing else was running on the cluster, and two guards were in place:

- the gateway's platform cap, lowered to `SPEND_CAP_USD=1`;
- a provider-side limit.

**Part a.** The same 40 synthetic support-ticket prompts went through the gateway twice, at concurrency 4 with `max_tokens` 256. One pass used a mock budget, the other a live budget. Every call succeeded. The mock is log-normal with median 2.0 s and σ 0.5, so its configured p95 is 4.55 s.

| | Latency p50 | Latency p95 | Fitted latency σ | Completion tokens, mean | Prompt tokens, median | Hit `max_tokens` |
|---|---|---|---|---|---|---|
| mock | 2.15 s | 5.63 s | 0.54 | 163 | 200 (fixed) | 6 / 40 |
| grok-4.20 | 1.68 s | 2.25 s | 0.19 | 116 | 230 | 0 / 40 |

**Part b.** An `llm: live` AgentSwarm with 20 tasks and 4 agents ran through the operator and KEDA. It reached **Succeeded** with 20/20 tasks and 6,231 tokens in 21 s. KEDA scaled it to 4 agents. The run cost $0.008 (part a cost $0.018).

**Reading the results:**

- **Latency:** the mock matches its own configuration (fitted σ 0.54 against 0.5). Its median is close to the real model's, but its tail is much wider: p95/p50 is 2.6× for the mock and 1.3× for grok.
- **Tokens:** the mock produces about 40% more completion tokens per call (mean 163 vs 116), and it sometimes truncates at `max_tokens`. The real model never did on these prompts.

So the mock is pessimistic in both respects:

- **Exp 3:** more tokens per call and longer calls put more tokens in flight. Post-call overshoot is therefore, if anything, overstated relative to this model. The reservation guarantee does not depend on the distribution.
- **Exp 1:** KEDA's advantage does not depend on the latency tail, because CPU stays low either way.

We did not recalibrate the mock. Doing so would have changed every committed result for a 40-call sample from one provider. A log-normal fit to the live calls gives latency median 1.6 s with σ 0.19, and completion median 114 with σ 0.19. So recalibrating would mean setting `MOCK_LATENCY_MEDIAN_S=1.6`, `MOCK_LATENCY_SIGMA=0.19`, `MOCK_COMPLETION_MEDIAN=114` and `MOCK_COMPLETION_SIGMA=0.19`.

An earlier pass of part a ran while the Exp 3 reruns were using the cluster. That pass had a mock p95 of 8.8 s, roughly twice the configured value, because of contention. It was discarded and the whole validation was rerun.

- **Figure:** `live_validation.png`, the latency and completion-token CDFs for mock and live.

### Cut from the original plan

- Steady and mixed-size workloads, and the second KEDA polling interval (Experiment 1)
- Exporting experiment data from Prometheus
- Experiment 4 reclaim on/off and the eviction-timing sweep

## Budget enforcement

Decided in wayfinder ticket #41 (map #37). Amends the key layout and admin API above.

### Units and fields

A **Budget** counts `prompt_tokens + completion_tokens`, unweighted and independent of provider. Money is the **Spend cap**'s job.

The budget hash `as:{team}:{swarm}:budget` holds:

| Field | Meaning |
|---|---|
| `limit` | token budget, from `PUT /admin/swarms/...` |
| `reserved` | tokens held by in-flight reservations (reservation mode only) |
| `used` | the counter the enforcement mode checks against; how it grows depends on the mode |
| `consumed` | ground truth: actual usage of every forwarded call, added when its response returns, in every mode |
| `exhausted` | `1` once the gateway has returned a 402 for this swarm; terminal |

**Overshoot** (tokens spent past budget) = `max(0, consumed − limit)`. It is returned by the admin GET and exported as the gauge `as_budget_overshoot_tokens`. It is Experiment 3's dependent variable. The harness computes it from Δ`as_tokens_used_total` (see Experiment protocol). That counter is the same ground truth as `consumed`, so the admin GET serves as a cross-check.

### Enforcement modes

One gateway-global env var, `BUDGET_MODE=reservation|post-call|self-report` (default `reservation`). You change modes between runs with `kubectl set env`, which restarts the gateway. There is no CRD field and no worker flag: the worker behaves the same in every mode.

| Mode | Before the call | After the call |
|---|---|---|
| `reservation` | atomic Lua check-and-reserve (below); 402 if it does not fit | settle (below) |
| `post-call` | non-atomic check: `used >= limit` → 402; nothing reserved | gateway adds actual usage to `used` |
| `self-report` | same non-atomic check as `post-call` | gateway does **not** touch `used`; the worker's usage report does |

In all modes the gateway adds actual usage to `consumed` when the response arrives.

**Usage report:** after writing its Result, the worker calls `POST /v1/usage` (header `X-Swarm`, body `{task_id, prompt_tokens, completion_tokens}`) in every mode. The gateway applies it to `used` only in `self-report` mode and ignores it otherwise. So in `self-report` the counter lags by the time the worker spends writing its result.

The worker reports after **every** task, never in batches. This is the most favourable version of self-reporting, and it adds no tunable batch size. It makes `self-report` overshoot match `post-call` in practice. That is a finding, not a defect: what matters is checking before a call, not who does the counting.

### Reservation (reservation mode)

- **Amount:** `est_prompt + max_tokens`.
  - **Live:** `est_prompt = ceil(len(prompt_chars) / 3)`, a deliberately pessimistic estimate that needs no tokenizer.
  - **Mock:** `est_prompt` = the mock's configured prompt tokens (200, per the Experiment protocol), which is exact. A character-based estimate would under-reserve for short prompts and show overshoot that the mode doesn't cause.
- **Admission (strict):** reject with 402 if `used + reserved + this_reservation > limit`. `max_tokens` is never shrunk to fit, so a swarm can end with an unused tail smaller than one request. That tail is reported, not fixed.
- **Atomicity:** one Lua script checks and reserves the Budget, and for live providers also the Spend cap (below).

### Settlement

| Outcome | Budget | Spend cap |
|---|---|---|
| Provider returns usage | `reserved −= reservation`, `used += actual` | reconcile to actual cost |
| Provider HTTP error (gateway returns 502) | release the whole reservation; charge 0 | release |
| Timeout / dropped connection (billing unknown) | charge the full reservation to `used` | keep the full reservation |
| Gateway crash between reserve and settle | reservation leaks | reservation leaks |

A leaked reservation is accepted: the gateway is single-replica and crashes are not part of Experiment 3. It is listed as a threat to validity.

### Exhaustion

- The first 402 `budget_exhausted` for a swarm sets `exhausted=1`. This is terminal: there are no top-ups, and `PUT` replaces the budget.
- The worker exits 0 on 402 (unchanged).
- The operator runs a kopf timer every 5 s that calls `GET /admin/swarms/{team}/{swarm}`. When `exhausted` is set, it follows #42's terminal-phase handling (delete the ScaledObject, scale the worker Deployment to 0), then sets `status.phase=BudgetExceeded` and `status.tokensUsed=consumed`. A swarm that already reached `Succeeded` stays `Succeeded`. The rest of the phase machine is #42's.
- Pods that restart during the ≤5 s before scale-down get 402 again and exit.

### Global spend cap

- `as:global:spend` holds micro-USD; the cap comes from env `SPEND_CAP_USD`.
- For **live providers only**, and in **every** budget mode (it is a safety rail, never an experiment variable), the same Lua script reserves the worst-case cost `est_in × in_price + max_tokens × out_price`, using the per-provider profile from #39.
- **Reconcile** from the response's usage. For xAI, use `usage.cost_in_usd_ticks`. If usage is missing, keep the full reservation.
- Over the cap, the gateway returns 503 `spend_cap_reached`.
- The counter is cumulative across runs. Reset it manually with `DELETE /admin/spend`. Also set each provider's own spend limit.

### API additions

- `GET /admin/swarms/{team}/{swarm}` returns `{limit, reserved, used, consumed, remaining, overshoot, exhausted}`.
- `POST /v1/usage`: the worker's usage report (above).
- `DELETE /admin/spend`: reset the Spend cap counter.

## Operator and AgentSwarm

A minimal kopf operator, run out-of-cluster (`kopf run`). It reaches Redis and the gateway at `REDIS_URL` and `GATEWAY_URL` through `kubectl port-forward`. Decided in wayfinder ticket #42.

### AgentSwarm spec (`swarms.csci6962.dev/v1`, namespaced)

The team is `metadata.namespace`, and `X-Swarm` is `{namespace}/{name}`.

```yaml
apiVersion: swarms.csci6962.dev/v1
kind: AgentSwarm
metadata: {name: research-a, namespace: team-a}
spec:
  goal: "Summarize support ticket {i}"  # prompt template; {i} = task index
  taskCount: 200          # optional; absent = seeded by an external producer
  maxTokensPerTask: 256   # default 256; becomes each task's max_tokens
  maxAgents: 10           # 1..20
  tokenBudget: 50000      # tokens
  llm: mock               # mock | live
```

- **Provider and model:** a swarm chooses only `mock` or `live`. Which live provider is used, and its model and prices, come from the gateway's configuration (`LIVE_PROVIDER` and the provider profile), not from the CRD.
- **Mutable fields:** `maxAgents` is the only one. Every other spec field is made immutable with a CEL rule (`self == oldSelf`). The update handler patches the ScaledObject's `maxReplicaCount`.
- **Admin API change:** the admin `PUT` body carries the swarm's mode, `{"token_limit": N, "llm": "mock|live"}`. This amends the gateway admin API above.

### Seeding

- **`taskCount` set:** the create handler calls the producer library in-process. It writes `meta.total_tasks` and `meta.seeded_at`, then XADDs all tasks in one burst. Task `i` has prompt `goal` with `{i}` substituted, and `max_tokens = maxTokensPerTask`. Seeding is skipped if `meta.total_tasks` already exists, so it is idempotent across operator restarts.
- **`taskCount` absent:** the operator only runs `XGROUP CREATE <stream> workers 0 MKSTREAM`. An external producer (the producer CLI or the experiment harness, e.g. for shaped arrivals) then seeds the stream.
- **Invariant for every producer:** `meta.total_tasks` is written before the first XADD.

### Owned resources

| Resource | Created on | Removed by |
|---|---|---|
| Deployment `{name}-worker` (replicas 0, worker env: Redis, stream, gateway URL, `X-Swarm`) | create | ownerReference (GC) |
| KEDA ScaledObject `{name}` (#40 config, `maxReplicaCount = maxAgents`) | create | ownerReference (GC); deleted early on a terminal phase |
| Gateway budget (`PUT /admin/swarms/{team}/{swarm}`) | create | finalizer |
| Redis keys `as:{team}:{swarm}:*` | seeding / group creation | finalizer |

- **Delete handler:** kopf's finalizer calls `DELETE /admin/swarms/{team}/{swarm}`, then deletes the swarm's `tasks`, `results` and `meta` keys.
- **Experiment data:** the experiment harness reads everything it needs before deleting a swarm.

### Phases

`Pending → Running → Succeeded | BudgetExceeded`

| Phase | Meaning |
|---|---|
| `Pending` | resources created; `meta.total_tasks` not yet known |
| `Running` | `meta.total_tasks` is known |
| `Succeeded` | `HLEN results >= total_tasks` (terminal) |
| `BudgetExceeded` | the gateway reports the budget `exhausted` and the swarm is not done (terminal) |

- **Status timer:** a kopf timer runs every 5 s on non-terminal swarms and evaluates these phases.
- **Succeeded:** poison tasks count as done, because they have a `failed` Result.
- **Order of checks:** if the swarm is both done and exhausted, `Succeeded` wins.
- **No `Failed` phase:** if the spend cap is reached, the swarm stays `Running` and the gateway's message goes in `status.message`. kopf's retries handle every other error.
- **Exhaustion signal:** `GET /admin/swarms/{team}/{swarm}` includes `exhausted: true`. The flag is sticky and set the first time the gateway refuses a call for this swarm with 402. Checking `remaining <= 0` is not enough, because with reservation a call can be refused while `remaining > 0`. The settlement rules behind the flag belong to #41.
- **Stop routine:** on entering either terminal phase, the operator deletes the ScaledObject, patches the Deployment to `replicas: 0`, and sets `finishedAt`. Without this, workers that exit 0 on a 402 would be restarted by the Deployment, and KEDA would keep the swarm awake while tasks remain queued.

### Status

| Field | Source |
|---|---|
| `phase` | the rules above |
| `tasksTotal` | `meta.total_tasks` |
| `tasksDone` | `HLEN results` |
| `tokensUsed` | gateway `consumed` (see Budget enforcement) |
| `agents` | Deployment `status.replicas` |
| `startedAt`, `finishedAt` | set on entering `Running` and on entering a terminal phase |
| `message` | last notable event (e.g. spend cap reached) |

- There are no conditions.
- **Printer columns:** Phase, Done, Total, Tokens, Agents, Age.
