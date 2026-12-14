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
| `as:team:{team}:rl` | rate-limit bucket | per-team rate limit | gateway only |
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

Accounting for Experiment 4: lost = `total_tasks − HLEN results` once the swarm has drained. Reprocessed = `dup_attempts`.

## Gateway HTTP API

The gateway exposes an OpenAI-compatible API, so the worker uses the plain `openai` SDK with `base_url` pointed at the gateway. The gateway forwards to the mock or to a live provider (OpenAI, xAI or Anthropic).

- `POST /v1/chat/completions`, with header `X-Swarm: {team}/{swarm}`. The team is derived from the swarm.
- Admin API, used by the operator (the gateway is the only writer of budget keys):
  - `PUT /admin/swarms/{team}/{swarm}` with body `{"token_limit": N}`: create or replace the budget
  - `GET /admin/swarms/{team}/{swarm}`: returns `{limit, reserved, used, consumed, remaining, overshoot, exhausted}`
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

**Overshoot** (tokens spent past budget) = `max(0, consumed − limit)`. It is returned by the admin GET and exported as the gauge `as_budget_overshoot_tokens`. It is Experiment 3's dependent variable, read from the admin GET at the end of each run.

### Enforcement modes

One gateway-global env var, `BUDGET_MODE=reservation|post-call|self-report` (default `reservation`). You change modes between runs with `kubectl set env`, which restarts the gateway. There is no CRD field and no worker flag: the worker behaves the same in every mode.

| Mode | Before the call | After the call |
|---|---|---|
| `reservation` | atomic Lua check-and-reserve (below); 402 if it does not fit | settle (below) |
| `post-call` | non-atomic check: `used >= limit` → 402; nothing reserved | gateway adds actual usage to `used` |
| `self-report` | same non-atomic check as `post-call` | gateway does **not** touch `used`; the worker's usage report does |

In all modes the gateway adds actual usage to `consumed` when the response arrives.

**Usage report:** after writing its Result, the worker calls `POST /v1/usage` (header `X-Swarm`, body `{task_id, prompt_tokens, completion_tokens}`) in every mode. The gateway applies it to `used` only in `self-report` mode and ignores it otherwise. So in `self-report` the counter lags by the time the worker spends writing its result.

### Reservation (reservation mode)

- **Amount:** `ceil(len(prompt_chars) / 3) + max_tokens`. This is a deliberately pessimistic estimate that needs no tokenizer. The mock reports `prompt_tokens = ceil(chars / 4)`, so with the mock the estimate always over-reserves.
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

## Open (decided in other tickets)

- Who seeds tasks, completion detection, and the AgentSwarm status fields: #42
