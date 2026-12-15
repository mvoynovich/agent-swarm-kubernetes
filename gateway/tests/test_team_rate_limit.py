"""Per-team gateway rate limit (Experiment 2 mitigation)."""

from conftest import SWARM, chat_body

TEAM_B = {"X-Swarm": "team-b/s1"}


async def test_team_limit_is_per_team_and_reserves_nothing(make_client, redis):
    c = await make_client(team_rate_limit_rps=2)
    for team in ("team-a", "team-b"):
        assert (
            await c.put(f"/admin/swarms/{team}/s1", json={"token_limit": 10**6})
        ).status_code < 300

    codes = [
        (await c.post("/v1/chat/completions", json=chat_body(i), headers=SWARM)).status_code
        for i in range(5)
    ]
    # Bucket capacity = rate: the first 2 pass, the burst beyond that is refused.
    assert codes[:2] == [200, 200] and 429 in codes[2:]
    r = await c.post("/v1/chat/completions", json=chat_body(9), headers=SWARM)
    if r.status_code == 429:
        assert r.json()["error"]["code"] == "rate_limited" and r.headers["Retry-After"] == "1"

    # team-b has its own bucket, untouched by team-a's burst.
    assert (
        await c.post("/v1/chat/completions", json=chat_body(0), headers=TEAM_B)
    ).status_code == 200

    # A refused call reserves nothing: reserved is back to 0 once the calls are done.
    st = (await c.get("/admin/swarms/team-a/s1")).json()
    assert st["reserved"] == 0


async def test_team_limit_off_by_default(make_client):
    c = await make_client()
    await c.put("/admin/swarms/team-a/s1", json={"token_limit": 10**6})
    codes = [
        (await c.post("/v1/chat/completions", json=chat_body(i), headers=SWARM)).status_code
        for i in range(5)
    ]
    assert codes == [200] * 5
