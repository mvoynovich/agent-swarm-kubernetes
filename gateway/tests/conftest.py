import os

import httpx
import pytest
from redis.asyncio import Redis

from gateway.app import create_app
from gateway.config import BudgetMode, Settings

# Tests need a real Redis 7 (the Lua scripts are the point). Default: the throwaway container
# `docker run -d --rm --name as-test-redis -p 6390:6379 redis:7.4-alpine`, DB 15.
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6390/15")


@pytest.fixture
async def redis():
    r = Redis.from_url(TEST_REDIS_URL)
    try:
        await r.ping()
    except Exception:  # pragma: no cover
        pytest.skip(f"no Redis at {TEST_REDIS_URL}")
    await r.flushdb()
    yield r
    await r.flushdb()
    await r.aclose()


def fast_settings(**kw) -> Settings:
    base = dict(mock_latency_median_s=0.05, mock_latency_sigma=0.3, spend_cap_usd=1.0)
    base.update(kw)
    return Settings(**base)


@pytest.fixture
def make_client(redis):
    clients = []

    async def _make(mode: BudgetMode = BudgetMode.RESERVATION, live_transport=None, **kw):
        s = fast_settings(budget_mode=mode, **kw)
        live_client = httpx.AsyncClient(transport=live_transport) if live_transport else None
        app = create_app(s, redis=redis, live_client=live_client)
        c = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://gw", timeout=30
        )
        clients.append(c)
        return c

    yield _make


def chat_body(i: int = 0, max_tokens: int = 256) -> dict:
    return {
        "model": "any",
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": f"Summarize support ticket {i}"}],
    }


SWARM = {"X-Swarm": "team-a/s1"}
