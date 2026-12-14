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

## Open (decided in other tickets)

- Budget reservation and settlement semantics, and the Experiment 3 modes: #41
- Who seeds tasks, completion detection, and the AgentSwarm status fields: #42
