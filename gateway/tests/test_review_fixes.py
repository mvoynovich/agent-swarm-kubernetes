"""Regression tests for the PR #46 review findings."""

import asyncio

import httpx
import pytest
from conftest import SWARM, chat_body
from test_live import live_swarm, spend, upstream

from gateway.config import BudgetMode

ADMIN = "/admin/swarms/team-a/s1"


async def in_flight(c, put_body=None, delete=False):
    """Start a slow call, replace or delete the budget mid-call, then let the call finish."""
    task = asyncio.create_task(c.post("/v1/chat/completions", json=chat_body(), headers=SWARM))
    await asyncio.sleep(0.15)
    if delete:
        assert (await c.delete(ADMIN)).status_code == 204
    else:
        await c.put(ADMIN, json=put_body)
    return await task


async def test_settle_after_re_put_does_not_touch_new_budget(make_client):
    c = await make_client(mock_latency_median_s=0.5, mock_latency_sigma=0.01)
    await c.put(ADMIN, json={"token_limit": 1000})
    r = await in_flight(c, {"token_limit": 1000})
    assert r.status_code == 200
    st = (await c.get(ADMIN)).json()
    assert (st["reserved"], st["used"], st["consumed"], st["remaining"]) == (0, 0, 0, 1000)


async def test_settle_after_delete_still_reconciles_spend(make_client):
    async def slow(req):
        await asyncio.sleep(0.4)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "x"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 30},
            },
        )

    c = await make_client(live_transport=httpx.MockTransport(slow), live_api_key="k")
    await live_swarm(c)
    r = await in_flight(c, delete=True)
    assert r.status_code == 200
    assert (await c.get(ADMIN)).status_code == 404
    assert await spend(c) == 17e-6  # actual cost, not the worst-case hold


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        {"usage": {"prompt_tokens": None, "completion_tokens": 3}},
        {"choices": [{"message": None}], "usage": {"prompt_tokens": 1, "completion_tokens": 3}},
    ],
)
async def test_malformed_2xx_is_502_and_keeps_hold(make_client, body):
    def handler(req):
        if isinstance(body, str):
            return httpx.Response(200, text=body)
        return httpx.Response(200, json=body)

    c = await make_client(live_transport=httpx.MockTransport(handler), live_api_key="k")
    await live_swarm(c)
    r = await c.post("/v1/chat/completions", json=chat_body(max_tokens=100), headers=SWARM)
    assert r.status_code == 502 and r.json()["error"]["code"] == "provider_error"
    st = (await c.get(ADMIN)).json()
    assert st["reserved"] == 0 and st["used"] > 0  # billing unknown: full hold charged


async def test_connect_error_releases_everything(make_client):
    c = await make_client(
        live_transport=upstream(raise_exc=httpx.ConnectError("refused")), live_api_key="k"
    )
    await live_swarm(c)
    r = await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    assert r.status_code == 502
    st = (await c.get(ADMIN)).json()
    assert st["reserved"] == st["used"] == st["consumed"] == 0
    assert await spend(c) == 0


async def test_auth_error_message_not_echoed(make_client):
    t = upstream(401, error={"message": "Incorrect API key provided: sk-...abcd"})
    c = await make_client(live_transport=t, live_api_key="k")
    await live_swarm(c)
    r = await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    assert r.status_code == 502 and "abcd" not in r.text


async def test_live_put_without_key_is_rejected(make_client, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    c = await make_client(live_provider="anthropic", live_api_key="")
    r = await c.put(ADMIN, json={"token_limit": 100, "llm": "live"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "live_unavailable"


def test_api_key_hidden_in_settings_repr():
    from gateway.config import Settings

    assert "supersecret" not in repr(Settings(live_api_key="supersecret"))


@pytest.mark.parametrize("header", ["a/b:c", "a:b/c", "A/b", "a/b/c", "/b", "a/"])
async def test_bad_swarm_names_rejected(make_client, header):
    c = await make_client()
    r = await c.post("/v1/chat/completions", json=chat_body(), headers={"X-Swarm": header})
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_swarm"


async def test_validation_errors_are_openai_style_400(make_client):
    c = await make_client()
    for r in (
        await c.put("/admin/swarms/team-a/b:c", json={"token_limit": 1}),
        await c.put(ADMIN, json={"token_limit": 10**13}),
        await c.post(
            "/v1/chat/completions", headers=SWARM, json={**chat_body(), "max_tokens": 10**7}
        ),
    ):
        assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request", r.text


@pytest.mark.parametrize("mode", [BudgetMode.POST_CALL, BudgetMode.SELF_REPORT])
async def test_exhausted_set_in_counting_modes(make_client, mode):
    c = await make_client(mode)
    await c.put(ADMIN, json={"token_limit": 0})
    r = await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    assert r.status_code == 402
    assert (await c.get(ADMIN)).json()["exhausted"] is True


async def test_delete_drops_gauge_series(make_client):
    c = await make_client()
    await c.put(ADMIN, json={"token_limit": 10_000})
    assert 'as_budget_remaining{provider="mock",swarm="s1"' in (await c.get("/metrics")).text
    await c.delete(ADMIN)
    assert "as_budget_remaining{" not in (await c.get("/metrics")).text


async def test_retry_after_rounds_up(make_client):
    t = upstream(429, error={"code": "rate_limit_exceeded"}, headers={"retry-after": "0.5"})
    c = await make_client(live_transport=t, live_api_key="k")
    await live_swarm(c)
    r = await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    assert r.headers["retry-after"] == "1"
