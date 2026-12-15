"""Live adapter and spend cap, against a fake upstream (no real API calls)."""

import httpx
from conftest import SWARM, chat_body

from gateway.budget import estimate_prompt_tokens


def upstream(status=200, usage=None, error=None, headers=None, raise_exc=None, seen=None):
    def handler(req: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(req)
        if raise_exc:
            raise raise_exc
        if status >= 400:
            return httpx.Response(status, json={"error": error or {}}, headers=headers)
        return httpx.Response(
            200,
            json={
                "model": "m",
                "choices": [{"message": {"role": "assistant", "content": "hi"}}],
                "usage": usage
                if usage is not None
                else {"prompt_tokens": 12, "completion_tokens": 30},
            },
        )

    return httpx.MockTransport(handler)


async def live_swarm(c, limit=10_000):
    await c.put("/admin/swarms/team-a/s1", json={"token_limit": limit, "llm": "live"})


async def spend(c) -> float:
    return (await c.get("/admin/spend")).json()["spend_usd"]


async def test_openai_request_shape_and_settlement(make_client):
    seen = []
    c = await make_client(
        live_transport=upstream(seen=seen), live_provider="openai", live_api_key="k"
    )
    await live_swarm(c)
    r = await c.post("/v1/chat/completions", json=chat_body(max_tokens=100), headers=SWARM)
    assert r.status_code == 200, r.text
    body = seen[0].read().decode()
    assert '"max_completion_tokens":100' in body and '"reasoning_effort":"none"' in body
    assert seen[0].headers["authorization"] == "Bearer k"
    st = (await c.get("/admin/swarms/team-a/s1")).json()
    assert st["used"] == st["consumed"] == 42 and st["reserved"] == 0
    # 12 * 0.10 + 30 * 0.50 per 1M = 16.2e-6 USD -> 17 micro-USD (rounded up)
    assert await spend(c) == 17e-6


async def test_anthropic_uses_max_tokens(make_client):
    seen = []
    c = await make_client(
        live_transport=upstream(seen=seen), live_provider="anthropic", live_api_key="k"
    )
    await live_swarm(c)
    await c.post("/v1/chat/completions", json=chat_body(max_tokens=100), headers=SWARM)
    assert '"max_tokens":100' in seen[0].read().decode()
    assert str(seen[0].url) == "https://api.anthropic.com/v1/chat/completions"


async def test_xai_cost_from_ticks_and_reasoning(make_client):
    usage = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "cost_in_usd_ticks": 25_000_000,
        "completion_tokens_details": {"reasoning_tokens": 7},
    }
    c = await make_client(
        live_transport=upstream(usage=usage), live_provider="xai", live_api_key="k"
    )
    await live_swarm(c)
    await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    st = (await c.get("/admin/swarms/team-a/s1")).json()
    assert st["consumed"] == 22  # reasoning reported outside completion_tokens is counted
    assert await spend(c) == 0.0025  # 25e6 ticks / 1e10 = 0.0025 USD


async def test_spend_cap_blocks_before_calling(make_client):
    seen = []
    # Worst case for chat_body(): ceil(26/3)=9 in + 256 out at $1.25/$2.50 per 1M = 652 micro-USD.
    c = await make_client(
        live_transport=upstream(seen=seen),
        live_provider="xai",
        live_api_key="k",
        spend_cap_usd=0.0006,
    )
    await live_swarm(c)
    r = await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    assert r.status_code == 503 and r.json()["error"]["code"] == "spend_cap_reached"
    assert seen == [] and await spend(c) == 0
    st = (await c.get("/admin/swarms/team-a/s1")).json()
    assert st["exhausted"] is False and st["reserved"] == 0


async def test_spend_cap_applies_in_post_call_mode(make_client):
    from gateway.config import BudgetMode

    c = await make_client(
        BudgetMode.POST_CALL,
        live_transport=upstream(),
        live_provider="xai",
        live_api_key="k",
        spend_cap_usd=0.0006,
    )
    await live_swarm(c)
    r = await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    assert r.status_code == 503


async def test_provider_rate_limit_passthrough(make_client):
    t = upstream(429, error={"code": "rate_limit_exceeded"}, headers={"retry-after": "3"})
    c = await make_client(live_transport=t, live_api_key="k")
    await live_swarm(c)
    r = await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    assert r.status_code == 429 and r.headers["retry-after"] == "3"
    assert await spend(c) == 0


async def test_provider_spend_error_is_hard_stop(make_client):
    t = upstream(429, error={"code": "insufficient_quota"})
    c = await make_client(live_transport=t, live_api_key="k")
    await live_swarm(c)
    r = await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    assert r.status_code == 503 and r.json()["error"]["code"] == "spend_cap_reached"


async def test_timeout_charges_full_hold(make_client):
    t = upstream(raise_exc=httpx.ReadTimeout("slow"))
    c = await make_client(live_transport=t, live_api_key="k")
    await live_swarm(c)
    r = await c.post("/v1/chat/completions", json=chat_body(max_tokens=100), headers=SWARM)
    assert r.status_code == 502
    st = (await c.get("/admin/swarms/team-a/s1")).json()
    hold = estimate_prompt_tokens(len("Summarize support ticket 0")) + 100
    assert st["reserved"] == 0 and st["used"] == st["consumed"] == hold
    assert await spend(c) > 0  # worst-case cost kept


async def test_missing_usage_keeps_full_hold(make_client):
    c = await make_client(live_transport=upstream(usage={}), live_api_key="k")
    await live_swarm(c)
    r = await c.post("/v1/chat/completions", json=chat_body(max_tokens=100), headers=SWARM)
    assert r.status_code == 502
    assert (await c.get("/admin/swarms/team-a/s1")).json()["used"] > 0


async def test_reset_spend(make_client):
    c = await make_client(live_transport=upstream(), live_api_key="k")
    await live_swarm(c)
    await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    assert await spend(c) > 0
    assert (await c.delete("/admin/spend")).status_code == 204
    assert await spend(c) == 0
