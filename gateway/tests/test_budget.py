import asyncio

from conftest import SWARM, chat_body

from gateway.config import BudgetMode


async def register(c, limit: int, llm: str = "mock"):
    r = await c.put("/admin/swarms/team-a/s1", json={"token_limit": limit, "llm": llm})
    assert r.status_code == 200, r.text
    return r.json()


async def state(c) -> dict:
    return (await c.get("/admin/swarms/team-a/s1")).json()


async def hammer(c, workers: int, tasks: int, report: bool = False) -> dict[int, int]:
    """`workers` concurrent agents pull from a shared queue of `tasks` until they get a 402."""
    queue = asyncio.Queue()
    for i in range(tasks):
        queue.put_nowait(i)
    codes: dict[int, int] = {}

    async def agent():
        while not queue.empty():
            i = queue.get_nowait()
            r = await c.post("/v1/chat/completions", json=chat_body(i), headers=SWARM)
            codes[r.status_code] = codes.get(r.status_code, 0) + 1
            if r.status_code == 402:
                return
            if report and r.status_code == 200:
                u = r.json()["usage"]
                await c.post(
                    "/v1/usage",
                    headers=SWARM,
                    json={
                        "task_id": f"t-{i}",
                        "prompt_tokens": u["prompt_tokens"],
                        "completion_tokens": u["completion_tokens"],
                    },
                )

    await asyncio.gather(*(agent() for _ in range(workers)))
    return codes


async def test_admin_roundtrip(make_client):
    c = await make_client()
    st = await register(c, 1000)
    assert st == {
        "limit": 1000,
        "reserved": 0,
        "used": 0,
        "consumed": 0,
        "remaining": 1000,
        "overshoot": 0,
        "exhausted": False,
        "llm": "mock",
    }
    assert (await c.delete("/admin/swarms/team-a/s1")).status_code == 204
    assert (await c.get("/admin/swarms/team-a/s1")).status_code == 404


async def test_unknown_swarm_and_bad_header(make_client):
    c = await make_client()
    assert (
        await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    ).status_code == 404
    r = await c.post("/v1/chat/completions", json=chat_body(), headers={"X-Swarm": "nope"})
    assert r.status_code == 400


async def test_reservation_settles_to_actual(make_client):
    c = await make_client()
    await register(c, 10_000)
    r = await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    assert r.status_code == 200
    u = r.json()["usage"]
    assert u["prompt_tokens"] == 200 and 1 <= u["completion_tokens"] <= 256
    st = await state(c)
    assert st["reserved"] == 0
    assert st["used"] == st["consumed"] == u["total_tokens"]


async def test_reservation_strict_admission(make_client):
    # Reservation is 200 + 256 = 456; a budget of 455 refuses the very first call.
    c = await make_client()
    await register(c, 455)
    r = await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    assert r.status_code == 402
    assert r.json()["error"]["code"] == "budget_exhausted"
    st = await state(c)
    assert st["exhausted"] is True and st["consumed"] == 0


async def test_exhausted_is_terminal(make_client):
    c = await make_client()
    await register(c, 455)
    await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    # Even a call that would fit is refused once exhausted.
    r = await c.post("/v1/chat/completions", json=chat_body(max_tokens=10), headers=SWARM)
    assert r.status_code == 402


async def test_reservation_never_overshoots_at_32(make_client):
    c = await make_client(BudgetMode.RESERVATION)
    await register(c, 20_000)
    codes = await hammer(c, workers=32, tasks=500)
    st = await state(c)
    assert codes[402] >= 1 and st["exhausted"]
    assert st["overshoot"] == 0
    assert st["reserved"] == 0  # every hold settled
    assert st["consumed"] <= 20_000


async def test_post_call_overshoots_with_concurrency(make_client):
    c = await make_client(BudgetMode.POST_CALL)
    await register(c, 20_000)
    await hammer(c, workers=32, tasks=500)
    st = await state(c)
    assert st["reserved"] == 0
    assert st["used"] == st["consumed"]
    assert st["overshoot"] > 0


async def test_post_call_single_agent_overshoots_at_most_one_call(make_client):
    c = await make_client(BudgetMode.POST_CALL)
    await register(c, 20_000)
    await hammer(c, workers=1, tasks=500)
    assert 0 <= (await state(c))["overshoot"] <= 456


async def test_self_report_counts_only_reports(make_client):
    c = await make_client(BudgetMode.SELF_REPORT)
    await register(c, 20_000)
    await hammer(c, workers=32, tasks=500, report=True)
    st = await state(c)
    assert st["overshoot"] > 0
    assert st["used"] <= st["consumed"]


async def test_self_report_without_reports_never_stops(make_client):
    c = await make_client(BudgetMode.SELF_REPORT)
    await register(c, 1_000)
    codes = await hammer(c, workers=4, tasks=20, report=False)
    assert codes == {200: 20}
    assert (await state(c))["used"] == 0


async def test_usage_report_ignored_outside_self_report(make_client):
    c = await make_client(BudgetMode.RESERVATION)
    await register(c, 1_000)
    r = await c.post(
        "/v1/usage",
        headers=SWARM,
        json={"task_id": "t-1", "prompt_tokens": 10, "completion_tokens": 10},
    )
    assert r.json() == {"applied": False}
    assert (await state(c))["used"] == 0


async def test_provider_error_releases_hold(make_client):
    c = await make_client(mock_error_rate=1.0)
    await register(c, 10_000)
    r = await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    assert r.status_code == 502 and r.json()["error"]["code"] == "provider_error"
    st = await state(c)
    assert st["reserved"] == st["used"] == st["consumed"] == 0


async def test_mock_rate_limit_is_429_and_releases(make_client):
    c = await make_client(mock_rate_limit_rps=1.0)
    await register(c, 10_000)
    rs = await asyncio.gather(
        *(c.post("/v1/chat/completions", json=chat_body(i), headers=SWARM) for i in range(5))
    )
    limited = [r for r in rs if r.status_code == 429]
    assert limited and all(r.headers["retry-after"] for r in limited)
    assert (await state(c))["reserved"] == 0


async def test_put_replaces_budget(make_client):
    c = await make_client()
    await register(c, 455)
    await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    st = await register(c, 5_000)
    assert st["exhausted"] is False and st["used"] == 0


async def test_metrics_exposed(make_client):
    c = await make_client()
    await register(c, 10_000)
    await c.post("/v1/chat/completions", json=chat_body(), headers=SWARM)
    text = (await c.get("/metrics")).text
    for name in (
        "as_requests_total",
        "as_tokens_used_total",
        "as_budget_remaining",
        "as_budget_overshoot_tokens",
        "as_llm_latency_seconds_bucket",
        'as_gateway_info{budget_mode="reservation"}',
    ):
        assert name in text, name
    assert 'kind="prompt"' in text and 'team="team-a"' in text
