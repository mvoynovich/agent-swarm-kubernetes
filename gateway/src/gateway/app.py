"""FastAPI LLM gateway: OpenAI-compatible chat endpoint plus the admin API.

Contract: docs/design.md ("Gateway HTTP API" and "Budget enforcement").
"""

from __future__ import annotations

import asyncio
import math
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Literal

import httpx
from fastapi import FastAPI, Header, Path, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field
from redis.asyncio import Redis

from .budget import MICRO, Admission, BudgetStore
from .config import Settings, get_settings
from .metrics import Metrics
from .providers import LiveProvider, MockProvider, ProviderError, ProviderTimeout, _TokenBucket

DEFAULT_MAX_TOKENS = 256


def error(status: int, code: str, message: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status_code=status, headers=headers
    )


# Team and swarm names are Kubernetes names (DNS-1123 labels), so they can't contain ':'
# and collide inside the `as:{team}:{swarm}:*` keys.
NAME_PATTERN = r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$"
_NAME = re.compile(NAME_PATTERN)


def parse_swarm(x_swarm: str | None) -> tuple[str, str] | None:
    if not x_swarm or x_swarm.count("/") != 1:
        return None
    team, swarm = x_swarm.split("/")
    return (team, swarm) if _NAME.fullmatch(team) and _NAME.fullmatch(swarm) else None


class ChatRequest(BaseModel, extra="allow"):
    model: str | None = None
    messages: list[dict]
    max_tokens: int | None = Field(default=None, ge=1, le=1_000_000)
    max_completion_tokens: int | None = Field(default=None, ge=1, le=1_000_000)


class UsageReport(BaseModel):
    task_id: str
    prompt_tokens: int = Field(ge=0, le=10**9)
    completion_tokens: int = Field(ge=0, le=10**9)


class BudgetPut(BaseModel):
    token_limit: int = Field(ge=0, le=10**12)
    llm: Literal["mock", "live"] = "mock"


def create_app(
    settings: Settings | None = None,
    redis: Redis | None = None,
    live_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    s = settings or get_settings()
    r = redis or Redis.from_url(s.redis_url)
    store = BudgetStore(r, s.budget_mode, s.spend_cap_usd)
    metrics = Metrics()
    metrics.info.labels(s.budget_mode.value).set(1)
    mock = MockProvider(s)
    # Per-team buckets live in-process: the gateway runs as a single replica.
    team_buckets: dict[str, _TokenBucket] = {}

    def team_allowed(team: str) -> bool:
        if s.team_rate_limit_rps <= 0:
            return True
        b = team_buckets.get(team)
        if b is None:
            b = team_buckets[team] = _TokenBucket(s.team_rate_limit_rps)
        return b.take()

    live_holder: dict[str, LiveProvider] = {}

    def live() -> LiveProvider:
        if "p" not in live_holder:
            live_holder["p"] = LiveProvider(s, live_client)
        return live_holder["p"]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        if redis is None:
            await r.aclose()

    app = FastAPI(title="agent-swarm gateway", lifespan=lifespan)
    app.state.settings, app.state.store, app.state.metrics = s, store, metrics

    @app.exception_handler(RequestValidationError)
    async def bad_request(_: Request, exc: RequestValidationError):
        # OpenAI-style body instead of FastAPI's 422 {"detail": ...}; see the error table.
        msg = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        return error(400, "bad_request", msg[:500])

    # --- LLM path --------------------------------------------------------------

    @app.post("/v1/chat/completions")
    async def chat(req: ChatRequest, x_swarm: str | None = Header(default=None)):
        ident = parse_swarm(x_swarm)
        if ident is None:
            return error(400, "bad_swarm", "X-Swarm header must be 'team/swarm'")
        team, swarm = ident
        st = await store.get(team, swarm)
        if st is None:
            return error(404, "unknown_swarm", f"no budget registered for {team}/{swarm}")
        try:
            provider = mock if st.llm == "mock" else live()
        except ValueError as e:
            return error(502, "provider_error", str(e))
        pname = provider.name
        max_tokens = req.max_completion_tokens or req.max_tokens or DEFAULT_MAX_TOKENS

        def count(code: int) -> None:
            metrics.requests.labels(team, swarm, pname, str(code)).inc()

        # Team rate limit before admission, so a rejected call never reserves budget.
        if not team_allowed(team):
            count(429)
            return error(
                429, "rate_limited", f"team {team} rate limit", headers={"Retry-After": "1"}
            )

        est = provider.estimate_prompt(req.messages)
        adm, ticket = await store.admit(
            team, swarm, est + max_tokens, provider.worst_case_cost_micro(est, max_tokens)
        )
        if adm is Admission.BUDGET_EXHAUSTED:
            count(402)
            return error(402, "budget_exhausted", f"budget for {team}/{swarm} is exhausted")
        if adm is Admission.SPEND_CAP:
            count(503)
            return error(503, "spend_cap_reached", "platform live-provider spend cap reached")
        if adm is Admission.UNKNOWN_SWARM:
            count(404)
            return error(404, "unknown_swarm", f"no budget registered for {team}/{swarm}")
        assert ticket is not None

        t0 = time.perf_counter()
        try:
            c = await provider.complete(swarm, req.messages, max_tokens)
        except ProviderError as e:
            await store.settle_error(ticket)
            if e.spend_limit:
                count(503)
                return error(503, "spend_cap_reached", f"provider spend limit: {e}")
            if e.status == 429:
                count(429)
                ra = str(max(1, math.ceil(e.retry_after or 1)))
                return error(
                    429, "rate_limited", f"provider rate limit: {e}", headers={"Retry-After": ra}
                )
            count(502)
            return error(502, "provider_error", f"provider returned {e.status}: {e}")
        except ProviderTimeout as e:
            await store.settle_unknown(ticket)
            count(502)
            return error(502, "provider_error", f"provider did not answer: {e}")
        except BaseException:
            # e.g. cancelled: never leak the hold, even if the cancellation is re-delivered.
            await asyncio.shield(store.settle_unknown(ticket))
            raise
        metrics.latency.labels(team, swarm, pname).observe(time.perf_counter() - t0)

        # Ground truth first, so a Redis error while settling can't lose it.
        metrics.tokens.labels(team, swarm, pname, "prompt").inc(c.prompt_tokens)
        metrics.tokens.labels(team, swarm, pname, "completion").inc(c.completion_tokens)
        after = await store.settle_usage(ticket, c.prompt_tokens, c.completion_tokens, c.cost_micro)
        if after is not None:
            metrics.budget(team, swarm, pname, after)
        count(200)
        return {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": c.model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": c.text},
                    "finish_reason": "length" if c.completion_tokens >= max_tokens else "stop",
                }
            ],
            "usage": {
                "prompt_tokens": c.prompt_tokens,
                "completion_tokens": c.completion_tokens,
                "total_tokens": c.prompt_tokens + c.completion_tokens,
            },
        }

    @app.post("/v1/usage")
    async def usage(rep: UsageReport, x_swarm: str | None = Header(default=None)):
        ident = parse_swarm(x_swarm)
        if ident is None:
            return error(400, "bad_swarm", "X-Swarm header must be 'team/swarm'")
        applied = await store.report_usage(*ident, rep.prompt_tokens + rep.completion_tokens)
        return {"applied": applied}

    # --- admin -----------------------------------------------------------------

    @app.put("/admin/swarms/{team}/{swarm}")
    async def put_budget(
        body: BudgetPut,
        team: str = Path(pattern=NAME_PATTERN),
        swarm: str = Path(pattern=NAME_PATTERN),
    ):
        if body.llm == "live":
            try:
                live()
            except ValueError as e:
                return error(400, "live_unavailable", str(e))
        st = await store.put(team, swarm, body.token_limit, body.llm)
        metrics.budget(team, swarm, "mock" if body.llm == "mock" else s.live_provider, st)
        return st.as_dict()

    @app.get("/admin/swarms/{team}/{swarm}")
    async def get_budget(
        team: str = Path(pattern=NAME_PATTERN), swarm: str = Path(pattern=NAME_PATTERN)
    ):
        st = await store.get(team, swarm)
        if st is None:
            return error(404, "unknown_swarm", f"no budget registered for {team}/{swarm}")
        return st.as_dict()

    @app.delete("/admin/swarms/{team}/{swarm}", status_code=204)
    async def delete_budget(
        team: str = Path(pattern=NAME_PATTERN), swarm: str = Path(pattern=NAME_PATTERN)
    ):
        await store.delete(team, swarm)
        metrics.forget(team, swarm, ("mock", s.live_provider))
        return Response(status_code=204)

    @app.get("/admin/spend")
    async def get_spend():
        return {"spend_usd": await store.spend_micro() / MICRO, "cap_usd": s.spend_cap_usd}

    @app.delete("/admin/spend", status_code=204)
    async def reset_spend():
        await store.reset_spend()
        return Response(status_code=204)

    # --- ops -------------------------------------------------------------------

    @app.get("/healthz")
    async def healthz():
        await r.ping()
        return {"ok": True, "budget_mode": s.budget_mode.value}

    @app.get("/metrics")
    async def prom(_: Request):
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    return app


def main() -> None:  # pragma: no cover
    import uvicorn

    uvicorn.run("gateway.app:create_app", factory=True, host="0.0.0.0", port=8000)
