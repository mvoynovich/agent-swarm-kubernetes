# Live providers: one OpenAI-compatible adapter for OpenAI, xAI and Anthropic

Checked 2026-12-14 against official provider docs only. Prices and model IDs change often, so check them again before a paid run.

## Question

Can one OpenAI-compatible Chat Completions adapter, selected by `LIVE_PROVIDER=openai|xai|anthropic` with a per-provider `base_url` and API key, serve all three providers well enough for **budget reservation** (reserve the worst-case cost before a call, then reconcile with actual usage) and a **hard spending cap** that behaves the same for every provider?

## TL;DR

**Yes, with conditions.** All three accept `POST {base_url}/chat/completions` with `Authorization: Bearer <key>`, return `usage.prompt_tokens` / `usage.completion_tokens` on success, and support `stream_options.include_usage`. The differences that matter for the budget:

- **xAI:** `max_completion_tokens` does **not** cap reasoning tokens ([xAI ref](https://docs.grok.com/developers/rest-api-reference/inference/chat-completions.md)). On a reasoning model the worst case therefore has no upper bound. Use a non-reasoning model, or `grok-4.3` with `reasoning_effort: "none"`. In xAI's own example, reasoning tokens are reported *outside* `completion_tokens`. xAI also returns the exact billed cost per request (`usage.cost_in_usd_ticks`) ([cost tracking](https://docs.grok.com/developers/cost-tracking.md)).
- **Anthropic (compat layer):** `max_tokens` is a strict cap that includes thinking ([thinking](https://platform.claude.com/docs/en/build-with-claude/thinking)). Thinking is on by default for Claude 5 models, is billed, and is not returned through the compat layer. `usage.*_details` is "Always empty", `n` must be 1, and the layer is documented as "not considered a long-term or production-ready solution" ([compat](https://platform.claude.com/docs/en/api/openai-sdk)).
- **OpenAI:** `max_completion_tokens` caps visible plus reasoning tokens ([chat ref](https://developers.openai.com/api/reference/resources/chat)). The old cheap models (`gpt-4o-mini`, `gpt-4.1-mini`, `gpt-5-nano`, `gpt-5.4-nano`) are deprecated. The current replacement is `gpt-6-luna` ([deprecations](https://developers.openai.com/api/docs/deprecations)).
- **None of the three** documents whether failed (4xx/5xx) requests are billed, or what usage is reported for a stream that is cut off. The adapter should keep the full reservation in both cases.

## Comparison

| | OpenAI | xAI (Grok) | Anthropic (OpenAI compat) |
|---|---|---|---|
| Base URL | `https://api.openai.com/v1` ([ref](https://developers.openai.com/api/reference/resources/chat)) | `https://api.x.ai/v1` ([ref](https://docs.grok.com/developers/rest-api-reference/inference/chat-completions.md)) | `https://api.anthropic.com/v1/` ([compat](https://platform.claude.com/docs/en/api/openai-sdk)) |
| Auth | `Authorization: Bearer $OPENAI_API_KEY` | `Authorization: Bearer $XAI_API_KEY` ([errors](https://docs.grok.com/developers/debugging.md)) | Bearer (`authorization` "Fully supported"); org-scoped keys also need `anthropic-workspace-id` ([compat](https://platform.claude.com/docs/en/api/openai-sdk)) |
| Chat Completions status | Current | "deprecated", "legacy"; Responses is recommended ([legacy](https://docs.grok.com/developers/model-capabilities/legacy/chat-completions.md)) | "not … long-term or production-ready" ([compat](https://platform.claude.com/docs/en/api/openai-sdk)) |
| Usage on success | `prompt_tokens`, `completion_tokens`, `*_details` | Same, plus `cost_in_usd_ticks` | `prompt_tokens`, `completion_tokens`, `total_tokens`; `*_details` "Always empty" |
| Usage when streaming | Only with `stream_options.include_usage`; final chunk only; may be lost if the stream is interrupted | Final chunk with `include_usage` ([cost](https://docs.grok.com/developers/cost-tracking.md)); the streaming guide shows usage on every chunk (conflict) | `stream_options` "Fully supported" |
| Usage on error / timeout | Not documented | Not documented | Not documented |
| Output cap param | `max_completion_tokens` (`max_tokens` deprecated) | `max_completion_tokens` (`max_tokens` deprecated) | `max_tokens` and `max_completion_tokens` both "Fully supported" |
| Cap includes reasoning? | **Yes** | **No**: "only applies to visible output tokens" | **Yes** (thinking counts toward `max_tokens`, strict) |
| Truncation `finish_reason` | `length` | `length` | `finish_reason` "Fully supported" (mapping not documented) |
| Rate-limit headers | `x-ratelimit-{limit,remaining,reset}-{requests,tokens}`, `Retry-After` | Not documented (SDK "honoring Retry-After") | `x-ratelimit-remaining-*`, `x-ratelimit-reset-*`, `x-ratelimit-requests`, `x-ratelimit-tokens`, `retry-after`, `x-request-id` |
| Error codes | 429 (rate or spend: check `error.code`), 500, 503 | 400/401/403/404/405/415/422/429 documented; 5xx not listed | Native codes: 400, 401, 402, 403, 404, 413, 429, 500, 504, 529 ([errors](https://platform.claude.com/docs/en/api/errors)); status through compat not stated |
| Cheap model, $/1M in / out | `gpt-6-luna` $0.10 / $0.50 | `grok-4.20-0309-non-reasoning` or `grok-4.3`, $1.25 / $2.50 | `claude-haiku-5-5` $0.10 / $0.50 (prompt ≤100k tokens) |

## OpenAI

- **Endpoint and auth:** `POST https://api.openai.com/v1/chat/completions` with `Authorization: Bearer $OPENAI_API_KEY` ([chat ref](https://developers.openai.com/api/reference/resources/chat)).
- **Usage:** includes `completion_tokens_details.reasoning_tokens` and `prompt_tokens_details.cached_tokens`.
  - When streaming, usage is present only with `stream_options: {"include_usage": true}`. It arrives as one extra chunk before `data: [DONE]`, with empty `choices`. If the stream is interrupted "you may not receive the final usage chunk" ([chat ref](https://developers.openai.com/api/reference/resources/chat)).
  - The reference does not say outright that `completion_tokens` includes reasoning tokens, but the `rejected_prediction_tokens` note says "like reasoning tokens, these tokens are still counted in the total" ([chat ref](https://developers.openai.com/api/reference/resources/chat)).
  - Reasoning tokens are billed as output tokens ([reasoning guide](https://developers.openai.com/api/docs/guides/reasoning)).
- **Cap:** `max_completion_tokens` is "an upper bound for the number of tokens that can be generated for a completion, including visible output tokens and reasoning tokens". `max_tokens` is "deprecated in favor of `max_completion_tokens`".
  - `finish_reason` values: `stop`, `length`, `tool_calls`, `content_filter`, `function_call` ([chat ref](https://developers.openai.com/api/reference/resources/chat)).
  - If the limit is hit during reasoning, you can "incur costs for input and reasoning tokens without receiving a visible response". OpenAI recommends reserving ≥25,000 tokens for reasoning and output ([reasoning guide](https://developers.openai.com/api/docs/guides/reasoning)).
- **Rate limits:**
  - Headers: `x-ratelimit-limit-requests`, `x-ratelimit-limit-tokens`, `x-ratelimit-remaining-requests`, `x-ratelimit-remaining-tokens`, `x-ratelimit-reset-requests`, `x-ratelimit-reset-tokens`, plus `*-project-tokens` variants when a project-scoped token limit applies.
  - Rate-limit token usage counts the larger of `max_tokens` and an estimate from the request's characters. "Each unsuccessful request can count toward your per-minute limit".
  - SDKs retry 2 times by default ([rate limits](https://developers.openai.com/api/docs/guides/rate-limits)).
- **Errors** ([error codes](https://developers.openai.com/api/docs/guides/error-codes)):
  - 429 covers two cases. Rate pacing: `rate_limit_exceeded`, `slow_down`. Billing or spend: `credit_balance_exhausted`, `organization_spend_limit_exceeded`, `project_spend_limit_exceeded`, `api_key_spend_limit_exceeded`, `organization_usage_limit_exceeded`. "Retrying billing, spend, or quota errors won't restore API access."
  - 500 is a server error. 503 `server_is_overloaded`: honor `Retry-After`.
  - Billing of failed requests: **not documented**.
- **Prices** (Standard tier, per 1M tokens; [pricing](https://developers.openai.com/api/docs/pricing)):

  | Model ID | Input | Cached input | Output | Status |
  |---|---|---|---|---|
  | `gpt-6-luna` | $0.10 | $0.01 | $0.50 | Current |
  | `gpt-5.6-luna` | $0.20 | $0.02 | $1.20 | Current |
  | `gpt-5.4-nano` | $0.20 | $0.02 | $1.25 | Deprecated, shutdown 2027-04-01 |
  | `gpt-5.4-mini` | $0.75 | $0.075 | $4.50 | No model-level deprecation listed |
  | `gpt-4.1-mini` | $0.40 | $0.10 | $1.60 | Deprecated, shutdown 2027-01-14 |
  | `gpt-4o-mini` | $0.15 | $0.075 | $0.60 | Deprecated, shutdown 2027-01-14 |

  `gpt-4.1-nano` was shut down 2026-10-23, and `gpt-5-mini` and `gpt-5-nano` on 2026-12-11. All are absent from the pricing page ([deprecations](https://developers.openai.com/api/docs/deprecations)).
- **`gpt-6-luna` details** ([model page](https://developers.openai.com/api/docs/models/gpt-6-luna)):
  - It is a reasoning model with default effort `medium`; `none` is accepted.
  - It supports `v1/chat/completions`, but "function calling there requires `reasoning_effort` set to `none`".
  - Max output is 128k tokens; context is 1.05M tokens (922k max input).
  - Prompts over 272k input tokens cost 2x for input and 1.5x for output.

## xAI (Grok)

- **Endpoint and auth:** `POST https://api.x.ai/v1/chat/completions` with `Authorization: Bearer <XAI_API_KEY>` ([ref](https://docs.grok.com/developers/rest-api-reference/inference/chat-completions.md), [errors](https://docs.grok.com/developers/debugging.md)).
  - Chat Completions is "the stateless, OpenAI-compatible predecessor of the Responses API". The guide marks it "deprecated and delivers strictly worse performance than the Responses API" ([legacy guide](https://docs.grok.com/developers/model-capabilities/legacy/chat-completions.md)).
  - `docs.x.ai` now 301-redirects to `docs.grok.com`.
- **Usage:** the response carries `prompt_tokens`, `completion_tokens`, `total_tokens`, `completion_tokens_details.reasoning_tokens`, `prompt_tokens_details.cached_tokens`, and `cost_in_usd_ticks` (1 USD = 10^10 ticks) ([ref](https://docs.grok.com/developers/rest-api-reference/inference/chat-completions.md)).
  - `cost_in_usd_ticks` is "the actual amount billed, after all applicable discounts" ([cost tracking](https://docs.grok.com/developers/cost-tracking.md)).
  - **Ambiguity:** the reference says `total_tokens` is "the sum of prompt token and completion token amount". Its own example shows `prompt_tokens: 32`, `completion_tokens: 9`, `reasoning_tokens: 94`, `total_tokens: 135`, which only adds up if reasoning is reported *outside* `completion_tokens`. Reasoning tokens "are billed as part of your total consumption" ([reasoning](https://docs.grok.com/developers/model-capabilities/text/reasoning.md)). Reconcile on `cost_in_usd_ticks`, or on `completion_tokens + reasoning_tokens`, not on `completion_tokens` alone.
- **Streaming usage:** `stream_options.include_usage` is documented and sends "an additional chunk … before the `data: [DONE]` message" ([ref](https://docs.grok.com/developers/rest-api-reference/inference/chat-completions.md)).
  - The cost-tracking page says to set it, and that cost appears only in the final chunk ([cost tracking](https://docs.grok.com/developers/cost-tracking.md)).
  - **Conflict:** the streaming guide's example chunks carry `usage` on every frame without `stream_options` ([streaming](https://docs.grok.com/developers/model-capabilities/text/streaming.md)).
- **Cap:** `max_completion_tokens` is "an upper bound … only applies to visible output tokens (i.e. does not apply to tokens used for reasoning or function calls). Defaults to 128,000 when unset". `max_tokens` is "[DEPRECATED]" ([ref](https://docs.grok.com/developers/rest-api-reference/inference/chat-completions.md)).
  - **So no request parameter strictly bounds billed output on a reasoning model.**
  - `finish_reason`: `stop`, `length` (limit reached), `end_turn`, or `null` mid-stream.
- **Reasoning control** ([reasoning](https://docs.grok.com/developers/model-capabilities/text/reasoning.md)):
  - `reasoning_effort` defaults to `high` on `grok-4.7`, `grok-4.6` and `grok-4.5`, and to `low` on `grok-4.3`.
  - "Only `grok-4.3` accepts `\"none\"`, which turns reasoning off". The other models return 400 for `none`.
- **Rate limits:** per-model RPS and TPM by tier; "Exceeding any limit returns a `429 Too Many Requests`". Reasoning and cached tokens count toward TPM ([rate limits](https://docs.grok.com/developers/rate-limits.md)).
  - Response headers are **not documented**. The SDK sample comment says "honoring Retry-After".
- **Errors:** 400, 401, 403, 404, 405, 415, 422 and 429 are documented. **5xx codes are not listed** ([debugging](https://docs.grok.com/developers/debugging.md)).
- **Billing:**
  - When prepaid credits run out with a $0 invoiced limit, "Your API requests will be automatically rejected". The status code is not documented ([billing](https://docs.grok.com/console/billing.md)).
  - Usage-guideline violations are still charged for generation, plus a $0.05 fee for pre-generation violations on the Responses API only ([pricing](https://docs.grok.com/developers/pricing.md)).
  - Billing of other failed requests: **not documented**.
- **Prices** (per 1M tokens, prompt <200k tokens; at ≥200k the whole request is billed at 2x) ([pricing](https://docs.grok.com/developers/pricing.md)):
  - `grok-4.3`, `grok-4.20-0309-reasoning` and `grok-4.20-0309-non-reasoning`: $1.25 input / $0.20 cached / $2.50 output.
  - `grok-4.7`: $2.00 / $0.50 / $6.00.
  - There is no "mini"/"fast" model on the public API. `grok-4-fast-*`, `grok-4-1-fast-*`, `grok-code-fast-1` and `grok-3` were retired on 2026-05-15 and now redirect to `grok-4.3`, billed at its prices ([retirement](https://docs.grok.com/developers/migration/may-15-retirement.md)).

## Anthropic (OpenAI SDK compatibility)

- **Status:** "primarily intended to test and compare model capabilities, and is not considered a long-term or production-ready solution for most use cases" ([compat](https://platform.claude.com/docs/en/api/openai-sdk)).
- **Endpoint and auth:** `base_url="https://api.anthropic.com/v1/"` with a Developer API key as the bearer token. "If your key is a personal or service account key … scoped to the organization, also send the `anthropic-workspace-id` header on every request."
- **Rate limits:** "Rate limits follow Anthropic's standard limits for the `/v1/messages` endpoint" ([compat](https://platform.claude.com/docs/en/api/openai-sdk)).
- **What the compat page says matters for budget logic** (quoted from [compat](https://platform.claude.com/docs/en/api/openai-sdk)):
  - `max_tokens` "Fully supported"; `max_completion_tokens` "Fully supported". **The page does not say whether either is required, or what default applies when both are omitted.** The native API's `max_tokens` has no `optional` marker ([messages ref](https://platform.claude.com/docs/en/api/messages/create)). Always send it.
  - `stream_options` "Fully supported". `n` "Must be exactly 1. Any other value returns a 400 error."
  - `reasoning_effort` "Ignored". `logprobs`, `top_logprobs`, `seed`, `service_tier`, `user`, `metadata`, `store` "Ignored".
  - Response `usage.completion_tokens`, `usage.prompt_tokens`, `usage.total_tokens` "Fully supported". `usage.completion_tokens_details` and `usage.prompt_tokens_details` "Always empty". `logprobs`, `service_tier`, `system_fingerprint` "Always empty".
  - "Prompt caching is not supported" (so there are no cache token fields to reconcile).
  - Thinking: "On Claude 5 models … thinking is on by default". "The response doesn't include Claude's thinking." Setting `thinking` to `{"type": "adaptive"}` returns 400.
  - Errors: "The compatibility layer maintains consistent error formats with the OpenAI API. However, the detailed error messages are not equivalent."
  - Headers: `x-ratelimit-limit-requests` and `x-ratelimit-limit-tokens` are "Not returned" (the limits are in `x-ratelimit-requests` and `x-ratelimit-tokens` instead). `x-ratelimit-remaining-*`, `x-ratelimit-reset-*`, `retry-after` and `x-request-id` are "Fully supported". `openai-version` and `openai-processing-ms` are "Not returned".
  - `temperature` below 1 or `top_p` other than 0.99 returns 400 on Claude 4.7+; `response_format` accepts only `json_schema` with `strict: true`.
- **Thinking billing and the cap** (native docs, [thinking](https://platform.claude.com/docs/en/build-with-claude/thinking)):
  - "the tokens Claude spends reasoning are billed as output tokens, even when the thinking text isn't returned to you, and they count toward `max_tokens`".
  - "`max_tokens`, which includes all thinking Claude generates in the current turn, is enforced as a strict limit". "Effort is soft guidance. `max_tokens` is a strict limit."
  - Haiku 5.5 accepts `thinking: {type: "disabled"}` at effort `high` or below. **Not documented:** whether the compat layer passes `disabled` through.
  - **Ambiguity:** the compat page does not say whether `usage.completion_tokens` includes thinking tokens. Since thinking is billed as output, assume it does and verify with a live call.
- **Native errors** ([errors](https://platform.claude.com/docs/en/api/errors)):
  - Codes: 400 `invalid_request_error` (also returned for a *self-set* spend limit), 401, 402 `billing_error`, 403, 404, 409, 413, 429 `rate_limit_error`, 500 `api_error`, 504 `timeout_error`, 529 `overloaded_error`.
  - Streams can fail after a 200.
  - The SDK retries 408, 409, 429 and ≥500, and honors `x-should-retry` and `retry-after`.
  - **Not stated:** whether the compat layer passes 529 through or maps it.
- **Native rate limits** ([rate limits](https://platform.claude.com/docs/en/api/rate-limits)):
  - Headers are `anthropic-ratelimit-{requests,tokens,input-tokens,output-tokens}-{limit,remaining,reset}`. The compat page does not say whether these are also returned.
  - The tier spend-cap 429 has `error.details.error_code: "enforced_spend_limit_reached"` and **no `retry-after`**. Ramp-limit 429s use `ramp_limit_exceeded`.
  - "The `max_tokens` parameter does not factor into OTPM rate limit calculations."
- **Failed-request billing:** **not documented** for the Messages API.
- **Prices** (per 1M tokens; [pricing](https://platform.claude.com/docs/en/about-claude/pricing), [models](https://platform.claude.com/docs/en/about-claude/models/overview)):
  - `claude-haiku-5-5`: $0.10 input / $0.50 output for prompts ≤100k tokens; $0.50 / $2.50 above 100k (the whole request).
  - `claude-haiku-4-5-20251001`: $1 / $5. `claude-sonnet-5-5`: $2 / $10.
  - Haiku 5.5 has thinking "Adaptive" with default effort `medium`, and max output of 128k tokens.

## Implications for budget reservation and the hard cap

1. **Reserve before the call:** `reserve = est_input_tokens × in_price(tier) + cap_tokens × out_price(tier)`.
   - Pick the price tier using the long-context threshold, applied to the whole request: OpenAI 272k, xAI 200k, Haiku 5.5 100k.
   - Pad the input estimate. Providers add hidden tokens: tool system prompts on Anthropic ([pricing](https://platform.claude.com/docs/en/about-claude/pricing)), "pre-defined tokens" on xAI ([billing FAQ](https://docs.grok.com/developers/faq/billing.md)).
   - Admit the call only if `spent + outstanding_reservations + reserve ≤ cap`.
2. **`cap_tokens` must bound everything billed as output.**
   - OpenAI: `max_completion_tokens` bounds this (it includes reasoning).
   - Anthropic: `max_tokens` bounds this (it includes thinking; strict).
   - **xAI reasoning models: nothing does.** Use `grok-4.20-0309-non-reasoning`, or `grok-4.3` with `reasoning_effort: "none"`. Otherwise the reservation is only an estimate and the cap can be overshot.
3. **Reconcile after the call.**
   - xAI: `cost_in_usd_ticks` is authoritative.
   - OpenAI and Anthropic: compute `prompt_tokens × in + completion_tokens × out`.
   - For xAI, if you compute from tokens, add `reasoning_tokens` (see the ambiguity above). Release the difference.
4. **Missing usage means charging the full reservation.**
   - This covers interrupted streams, timeouts, mid-stream errors, 5xx, and any response without a `usage` object. No provider documents usage or billing for these.
   - Optionally true it up later from provider usage dashboards or APIs.
   - 4xx validation errors that fail before generation are *probably* unbilled, but this is undocumented. Keep the conservative path.
5. **Retries are new reservations.** Each retry must reserve again (OpenAI: unsuccessful requests count toward rate limits).
   - Disable SDK auto-retries so the budget layer sees every attempt. OpenAI advises not stacking retry layers ([rate limits](https://developers.openai.com/api/docs/guides/rate-limits)).
   - Retry 429 (rate), 500, 503 and 529 with `retry-after` or backoff and a bounded attempt count.
   - **Never retry spend or quota errors.** These are OpenAI 429 with `*_spend_limit_exceeded` / `credit_balance_exhausted`; Anthropic 429 `enforced_spend_limit_reached` (no `retry-after`) or 400 for a self-set spend limit; xAI credit-depleted rejections. Treat them as a hard stop, the same as the local cap.
6. **Set a provider-side spend limit as a backstop** to the local cap. All three have one: OpenAI project/key spend limits, Anthropic Console spend limits, xAI prepaid credits with a $0 invoiced limit.

## Recommendation

- **Design:** use one adapter that speaks OpenAI Chat Completions, with a small per-provider profile: `base_url`, key env var, `model`, `in_price`/`out_price` with long-context tier, cap parameter name, reasoning control, `extra_headers`, and how to read cost. Keep usage normalisation (`billable_output = completion_tokens (+ reasoning_tokens on xAI)`) and error classification (retryable vs spend-stop vs fatal) in the profile, not in callers.
- **Defaults:**

  | `LIVE_PROVIDER` | Model | Request params |
  |---|---|---|
  | `openai` | `gpt-6-luna` | `max_completion_tokens=N`, `reasoning_effort="none"` (required for tool calls on Chat Completions; makes cost predictable), `n=1` |
  | `xai` | `grok-4.20-0309-non-reasoning` (alt: `grok-4.3` + `reasoning_effort="none"`) | `max_completion_tokens=N`, `n=1`; read `usage.cost_in_usd_ticks` |
  | `anthropic` | `claude-haiku-5-5` | `max_tokens=N` (always send), `n=1`; no `temperature`/`top_p`; org-scoped keys need `anthropic-workspace-id` |

- **Always:** if streaming, send `stream: true` with `stream_options: {"include_usage": true}`. Otherwise use non-streaming (simplest: usage arrives in one body). Disable SDK retries. Keep N modest, since the reservation scales with it.
- **Fallback:**
  - On missing usage, keep the full reservation.
  - On retryable errors, re-reserve and back off.
  - On spend or quota errors, or when the local cap is reached, stop the swarm. Do not fail over to another provider automatically; a single, deliberate `LIVE_PROVIDER` keeps the cap meaning the same thing.
- **Optional:** call `/v1/messages` natively for Anthropic if the compat layer's limits start to matter (production-readiness caveat, no thinking control, empty usage details).

## Open questions / risks

- **Billing of failed and interrupted requests** is undocumented by all three providers. Measure it with a small live test (cancel a stream mid-way and compare dashboard usage).
- **xAI accounting:** whether `completion_tokens` excludes `reasoning_tokens` (the example says yes, the field text says no). Also whether streaming usage needs `include_usage` (the guides conflict). xAI rate-limit response headers and 5xx codes are undocumented.
- **Anthropic compat gaps:**
  - Whether `usage.completion_tokens` includes thinking tokens.
  - Whether `thinking: {"type":"disabled"}` is honoured via `extra_body`.
  - Whether 529 and `anthropic-ratelimit-*` headers come through unchanged.
  - The default when `max_tokens` is omitted.
- **Model churn:** OpenAI retired or deprecated every cheap model from 2024–25 within the last few months, and xAI retired all "fast" models in May 2026. Pin explicit model IDs and keep a price table in config, not in code.
- **xAI Chat Completions is deprecated** in favour of Responses, and **Anthropic compat is not production-grade**. A single Chat Completions adapter carries deprecation risk on two of three providers.

## Sources

- OpenAI Chat Completions reference: https://developers.openai.com/api/reference/resources/chat (redirect target of https://platform.openai.com/docs/api-reference/chat/create)
- OpenAI pricing: https://developers.openai.com/api/docs/pricing
- OpenAI rate limits: https://developers.openai.com/api/docs/guides/rate-limits
- OpenAI error codes: https://developers.openai.com/api/docs/guides/error-codes
- OpenAI reasoning guide: https://developers.openai.com/api/docs/guides/reasoning
- OpenAI deprecations: https://developers.openai.com/api/docs/deprecations
- OpenAI gpt-6-luna: https://developers.openai.com/api/docs/models/gpt-6-luna
- OpenAI gpt-5.4-nano: https://developers.openai.com/api/docs/models/gpt-5.4-nano
- xAI Chat Completions reference: https://docs.grok.com/developers/rest-api-reference/inference/chat-completions.md
- xAI Chat Completions (legacy) guide: https://docs.grok.com/developers/model-capabilities/legacy/chat-completions.md
- xAI pricing: https://docs.grok.com/developers/pricing.md
- xAI models: https://docs.grok.com/developers/models.md
- xAI rate limits: https://docs.grok.com/developers/rate-limits.md
- xAI debugging errors: https://docs.grok.com/developers/debugging.md
- xAI cost tracking: https://docs.grok.com/developers/cost-tracking.md
- xAI reasoning: https://docs.grok.com/developers/model-capabilities/text/reasoning.md
- xAI streaming: https://docs.grok.com/developers/model-capabilities/text/streaming.md
- xAI billing: https://docs.grok.com/console/billing.md
- xAI billing FAQ: https://docs.grok.com/developers/faq/billing.md
- xAI May 15 2026 retirement: https://docs.grok.com/developers/migration/may-15-retirement.md
- xAI API reference (Responses): https://docs.grok.com/docs/api-reference (redirect target of https://docs.x.ai/docs/api-reference)
- Anthropic OpenAI SDK compatibility: https://platform.claude.com/docs/en/api/openai-sdk (redirect target of https://docs.claude.com/en/api/openai-sdk)
- Anthropic pricing: https://platform.claude.com/docs/en/about-claude/pricing
- Anthropic models overview: https://platform.claude.com/docs/en/about-claude/models/overview
- Anthropic rate limits: https://platform.claude.com/docs/en/api/rate-limits
- Anthropic errors: https://platform.claude.com/docs/en/api/errors
- Anthropic thinking: https://platform.claude.com/docs/en/build-with-claude/thinking
- Anthropic Messages create reference: https://platform.claude.com/docs/en/api/messages/create
