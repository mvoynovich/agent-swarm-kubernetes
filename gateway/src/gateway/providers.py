"""Upstream LLM providers: the seeded mock and one OpenAI-compatible live adapter."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import time
from dataclasses import dataclass

import httpx

from .budget import MICRO, estimate_prompt_tokens
from .config import Settings


@dataclass(frozen=True)
class Completion:
    text: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost_micro: int  # actual cost in micro-USD; 0 for the mock


class ProviderError(Exception):
    """The provider answered with an error. Nothing is charged to the budget."""

    def __init__(
        self, status: int, message: str, retry_after: float | None = None, spend_limit: bool = False
    ):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.spend_limit = spend_limit  # provider-side spend/quota stop: hard stop


class ProviderTimeout(Exception):
    """No answer (timeout or dropped connection). Billing unknown."""


def prompt_chars(messages: list[dict]) -> int:
    n = 0
    for m in messages:
        c = m.get("content", "")
        if isinstance(c, str):
            n += len(c)
        elif isinstance(c, list):  # content parts
            n += sum(len(p.get("text", "")) for p in c if isinstance(p, dict))
    return n


# --- mock ----------------------------------------------------------------------


class _TokenBucket:
    def __init__(self, rate: float):
        self.rate = rate
        self.capacity = max(1.0, rate)  # a rate below 1/s still admits one call
        self.tokens = self.capacity
        self.t = time.monotonic()

    def take(self) -> bool:
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.t) * self.rate)
        self.t = now
        if self.tokens >= 1:
            self.tokens -= 1
            return True
        return False


class MockProvider:
    """Canned responses with configurable latency, token counts, errors and rate limit.

    Each call's randomness is derived from (seed, swarm, prompt, max_tokens), so a given task
    gets the same response regardless of how concurrent calls interleave, and a retry of the
    same task reproduces it.
    """

    name = "mock"

    def __init__(self, s: Settings):
        self.s = s
        self.bucket = _TokenBucket(s.mock_rate_limit_rps) if s.mock_rate_limit_rps > 0 else None

    def estimate_prompt(self, messages: list[dict]) -> int:
        return self.s.mock_prompt_tokens  # exact: the mock reports this fixed count

    def worst_case_cost_micro(self, est_prompt: int, max_tokens: int) -> int:
        return 0

    def sample(self, swarm: str, messages: list[dict], max_tokens: int) -> tuple[float, int, bool]:
        """Return (latency_s, completion_tokens, fail) for one call. Pure function of inputs."""
        key = f"{self.s.mock_seed}|{swarm}|{max_tokens}|" + "\x1e".join(
            str(m.get("content", "")) for m in messages
        )
        rng = random.Random(key)
        latency = rng.lognormvariate(
            math.log(self.s.mock_latency_median_s), self.s.mock_latency_sigma
        )
        completion = rng.lognormvariate(
            math.log(self.s.mock_completion_median), self.s.mock_completion_sigma
        )
        completion = max(1, min(max_tokens, round(completion)))
        fail = rng.random() < self.s.mock_error_rate
        return latency, completion, fail

    async def complete(self, swarm: str, messages: list[dict], max_tokens: int) -> Completion:
        if self.bucket and not self.bucket.take():
            raise ProviderError(429, "mock provider rate limit", retry_after=1.0)
        latency, completion, fail = self.sample(swarm, messages, max_tokens)
        await asyncio.sleep(latency)
        if fail:
            raise ProviderError(500, "mock provider error")
        return Completion(
            text=" ".join(["lorem"] * completion),
            model="mock",
            prompt_tokens=self.s.mock_prompt_tokens,
            completion_tokens=completion,
            cost_micro=0,
        )


# --- live ----------------------------------------------------------------------


@dataclass(frozen=True)
class Profile:
    base_url: str
    model: str
    price_in: float  # USD per 1M tokens
    price_out: float
    cap_param: str
    key_env: str
    extra: dict


# Model IDs and prices from the live-provider research (#39), checked 2026-12-14.
# They change often: override with LIVE_MODEL / LIVE_PRICE_IN / LIVE_PRICE_OUT.
PROFILES: dict[str, Profile] = {
    "openai": Profile(
        "https://api.openai.com/v1",
        "gpt-6-luna",
        0.10,
        0.50,
        "max_completion_tokens",
        "OPENAI_API_KEY",
        {"reasoning_effort": "none"},
    ),
    "xai": Profile(
        "https://api.x.ai/v1",
        "grok-4.20-0309-non-reasoning",
        1.25,
        2.50,
        "max_completion_tokens",
        "XAI_API_KEY",
        {},
    ),
    "anthropic": Profile(
        "https://api.anthropic.com/v1",
        "claude-haiku-5-5",
        0.10,
        0.50,
        "max_tokens",
        "ANTHROPIC_API_KEY",
        {},
    ),
}

# Provider error codes that mean "out of money", not "slow down": a hard stop, never retried.
_SPEND_CODES = {
    "insufficient_quota",
    "credit_balance_exhausted",
    "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded",
    "api_key_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
    "enforced_spend_limit_reached",
    "billing_error",
}

XAI_TICKS_PER_USD = 10**10

log = logging.getLogger("gateway.providers")


class LiveProvider:
    def __init__(self, s: Settings, client: httpx.AsyncClient | None = None):
        if s.live_provider not in PROFILES:
            raise ValueError(f"LIVE_PROVIDER must be one of {sorted(PROFILES)}")
        p = PROFILES[s.live_provider]
        self.name = s.live_provider
        self.profile = p
        self.model = s.live_model or p.model
        self.price_in = p.price_in if s.live_price_in is None else s.live_price_in
        self.price_out = p.price_out if s.live_price_out is None else s.live_price_out
        self.api_key = s.live_api_key.get_secret_value() or os.environ.get(p.key_env, "")
        if not self.api_key:
            raise ValueError(
                f"live provider {self.name} has no API key (LIVE_API_KEY or {p.key_env})"
            )
        # SDK-style retries stay off: every retry would need a fresh reservation.
        self.client = client or httpx.AsyncClient(timeout=s.live_timeout_s)

    def estimate_prompt(self, messages: list[dict]) -> int:
        return estimate_prompt_tokens(prompt_chars(messages))

    def cost_micro(self, prompt_tokens: int, completion_tokens: int) -> int:
        usd = (prompt_tokens * self.price_in + completion_tokens * self.price_out) / 1_000_000
        return math.ceil(usd * MICRO)

    def worst_case_cost_micro(self, est_prompt: int, max_tokens: int) -> int:
        return self.cost_micro(est_prompt, max_tokens)

    async def complete(self, swarm: str, messages: list[dict], max_tokens: int) -> Completion:
        body = {
            "model": self.model,
            "messages": messages,
            self.profile.cap_param: max_tokens,
            **self.profile.extra,
        }
        try:
            r = await self.client.post(
                f"{self.profile.base_url}/chat/completions",
                json=body,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            # Never reached the provider: billing is known to be zero.
            raise ProviderError(502, f"could not connect to {self.name}") from e
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise ProviderTimeout(type(e).__name__) from e
        if r.status_code >= 400:
            raise _error_from(r)
        try:
            return self._parse(r.json())
        except (ValueError, TypeError, KeyError, IndexError, AttributeError) as e:
            # Billing unknown: keep the full hold, as for missing usage.
            raise ProviderTimeout("malformed provider response") from e

    def _parse(self, data: dict) -> Completion:
        usage = data.get("usage") or {}
        if usage.get("prompt_tokens") is None or usage.get("completion_tokens") is None:
            raise ValueError("response carried no usage")
        pt = int(usage["prompt_tokens"])
        ct = int(usage["completion_tokens"])
        reasoning = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
        if self.name == "xai":
            ct += reasoning  # xAI reports reasoning outside completion_tokens
        ticks = usage.get("cost_in_usd_ticks")
        cost = (
            math.ceil(int(ticks) * MICRO / XAI_TICKS_PER_USD)
            if ticks is not None
            else self.cost_micro(pt, ct)
        )
        text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
        return Completion(text, data.get("model", self.model), pt, ct, cost)


def _error_from(r: httpx.Response) -> ProviderError:
    try:
        err = r.json().get("error") or {}
    except ValueError:
        err = {}
    codes = {
        str(err.get("code") or ""),
        str(err.get("type") or ""),
        str((err.get("details") or {}).get("error_code") or ""),
    }
    ra = r.headers.get("retry-after")
    try:
        retry_after = float(ra) if ra else None
        if retry_after is not None and not math.isfinite(retry_after):
            retry_after = None
    except ValueError:
        retry_after = None
    spend = r.status_code == 402 or bool(codes & _SPEND_CODES)
    upstream_msg = str(err.get("message") or r.text[:200])
    if r.status_code in (401, 403):
        # Upstream auth messages can echo part of the key: keep them server-side.
        log.warning("provider rejected credentials (%s): %s", r.status_code, upstream_msg)
        upstream_msg = "provider rejected credentials"
    return ProviderError(
        r.status_code,
        upstream_msg,
        retry_after=retry_after,
        spend_limit=spend,
    )
