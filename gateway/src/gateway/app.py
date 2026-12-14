"""FastAPI LLM gateway: OpenAI-compatible chat endpoint plus the admin API.

Contract: docs/design.md ("Gateway HTTP API" and "Budget enforcement").
"""

from __future__ import annotations

import time
import uuid
from contextlib import asynccontextmanager
from typing import Literal

import httpx
from fastapi import FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field
from redis.asyncio import Redis

from .budget import MICRO, Admission, BudgetStore
from .config import Settings, get_settings
from .metrics import Metrics
from .providers import LiveProvider, MockProvider, ProviderError, ProviderTimeout

DEFAULT_MAX_TOKENS = 256


def error(status: int, code: str, message: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse(
        {"error": {"code": code, "message": message}}, status_code=status, headers=headers
    )


def parse_swarm(x_swarm: str | None) -> tuple[str, str] | None:
    if not x_swarm or x_swarm.count("/") != 1:
        return None
    team, swarm = x_swarm.split("/")
    return (team, swarm) if team and swarm else None


class ChatRequest(BaseModel, extra="allow"):
    model: str | None = None
    messages: list[dict]
    max_tokens: int | None = Field(default=None, ge=1)
    max_completion_tokens: int | None = Field(default=None, ge=1)


class UsageReport(BaseModel):
    task_id: str
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)


class BudgetPut(BaseModel):
    token_limit: int = Field(ge=0)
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
                ra = str(int(e.retry_after or 1))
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
            await store.settle_unknown(ticket)  # e.g. cancelled: never leak the hold
            raise
        metrics.latency.labels(team, swarm, pname).observe(time.perf_counter() - t0)

        after = await store.settle_usage(ticket, c.prompt_tokens, c.completion_tokens, c.cost_micro)
        metrics.tokens.labels(team, swarm, pname, "prompt").inc(c.prompt_tokens)
        metrics.tokens.labels(team, swarm, pname, "completion").inc(c.completion_tokens)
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
    async def put_budget(team: str, swarm: str, body: BudgetPut):
        st = await store.put(team, swarm, body.token_limit, body.llm)
        metrics.budget(team, swarm, "mock" if body.llm == "mock" else s.live_provider, st)
        return st.as_dict()

    @app.get("/admin/swarms/{team}/{swarm}")
    async def get_budget(team: str, swarm: str):
        st = await store.get(team, swarm)
        if st is None:
            return error(404, "unknown_swarm", f"no budget registered for {team}/{swarm}")
        return st.as_dict()

    @app.delete("/admin/swarms/{team}/{swarm}", status_code=204)
    async def delete_budget(team: str, swarm: str):
        await store.delete(team, swarm)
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
