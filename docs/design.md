# Design: shared contract

The contract that the producer, worker, gateway and operator all build against. Terms follow [`GLOSSARY.md`](../GLOSSARY.md). Decided in wayfinder ticket #38 (map #37).

## Redis key layout

All keys share the prefix `as:`. `{team}` is the team's namespace and `{swarm}` is the AgentSwarm name.

| Key | Type | Contents | Writer |
|---|---|---|---|
| `as:{team}:{swarm}:tasks` | stream | one entry per task (below); consumer group `workers` | producer |
| `as:{team}:{swarm}:results` | hash | `task_id` → result JSON | worker (`HSETNX`) |
| `as:{team}:{swarm}:meta` | hash | `total_tasks`, `seeded_at`, `dup_attempts` | producer, worker |
| `as:{team}:{swarm}:budget` | hash | `limit`, `reserved`, `used` | gateway only |
| `as:team:{team}:rl` | rate-limit bucket | per-team rate limit | gateway only |
| `as:global:spend` | counter | live-provider spend against the spend cap | gateway only |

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

Accounting for Experiment 4: lost = `total_tasks − HLEN results` once the swarm has drained. Reprocessed = `dup_attempts`.

## Gateway HTTP API

The gateway exposes an OpenAI-compatible API, so the worker uses the plain `openai` SDK with `base_url` pointed at the gateway. The gateway forwards to the mock or to a live provider (OpenAI, xAI or Anthropic).

- `POST /v1/chat/completions`, with header `X-Swarm: {team}/{swarm}`. The team is derived from the swarm.
- Admin API, used by the operator (the gateway is the only writer of budget keys):
  - `PUT /admin/swarms/{team}/{swarm}` with body `{"token_limit": N}`: create or replace the budget
  - `GET /admin/swarms/{team}/{swarm}`: returns `{limit, reserved, used, remaining}`
  - `DELETE /admin/swarms/{team}/{swarm}`
- `GET /healthz`, `GET /metrics`

### Errors

Errors use an OpenAI-style body, `{"error": {"code": "...", "message": "..."}}`.

| Status | `code` | Worker behaviour |
|---|---|---|
| 402 | `budget_exhausted` | stop pulling; exit 0 |
| 429 | `rate_limited` (with `Retry-After`) | back off; no `XACK` |
| 503 | `spend_cap_reached` | stop pulling; exit 0 |
| 502 | `provider_error` | no `XACK`; the task is reclaimed later |

## Metrics

- Every gateway and worker metric is prefixed `as_` and carries `team` and `swarm` labels. Gateway metrics also carry `provider`.
- Example names: `as_tokens_used_total`, `as_task_latency_seconds`.
- The full metric list comes from the experiment-protocol ticket (#43).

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
| `tokensUsed` | gateway `used` |
| `agents` | Deployment `status.replicas` |
| `startedAt`, `finishedAt` | set on entering `Running` and on entering a terminal phase |
| `message` | last notable event (e.g. spend cap reached) |

- There are no conditions.
- **Printer columns:** Phase, Done, Total, Tokens, Agents, Age.

## Open (decided in other tickets)

- Budget reservation and settlement semantics, and the Experiment 3 modes: #41. #42 needs `exhausted` on the admin `GET`.
