import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from conftest import SWARM, TEAM, make_worker, register, seed

from worker.main import Fatal, Stop

STREAM = f"as:{TEAM}:{SWARM}:tasks"
RESULTS = f"as:{TEAM}:{SWARM}:results"
META = f"as:{TEAM}:{SWARM}:meta"


def results(r) -> dict[str, dict]:
    return {k: json.loads(v) for k, v in r.hgetall(RESULTS).items()}


def pending(r) -> int:
    return r.xpending(STREAM, "workers")["pending"]


def test_end_to_end_three_workers(redis, gateway):
    url = gateway()
    register(url)
    seed(redis, 30)
    with ThreadPoolExecutor(3) as ex:
        stops = list(ex.map(lambda n: make_worker(url, f"w{n}").run(exit_when_idle=True), range(3)))
    assert stops == [Stop.IDLE] * 3
    res = results(redis)
    assert len(res) == 30 and pending(redis) == 0
    assert all(v["status"] == "ok" and v["attempts"] == 1 for v in res.values())
    assert {v["worker"] for v in res.values()} <= {"w0", "w1", "w2"}
    tokens = sum(v["prompt_tokens"] + v["completion_tokens"] for v in res.values())
    budget = httpx.get(f"{url}/admin/swarms/{TEAM}/{SWARM}").json()
    assert budget["consumed"] == tokens and budget["reserved"] == 0
    assert redis.hget(META, "dup_attempts") is None


def test_budget_exhaustion_stops_worker(redis, gateway):
    url = gateway()
    register(url, limit=1000)  # reservation 200 + 64 = 264 -> only a few calls fit
    seed(redis, 20)
    assert make_worker(url).run() is Stop.BUDGET
    assert 0 < len(results(redis)) < 20
    assert httpx.get(f"{url}/admin/swarms/{TEAM}/{SWARM}").json()["overshoot"] == 0


def test_spend_cap_stops_worker(redis, gateway, monkeypatch):
    def capped(*a, **k):
        resp = httpx.Response(
            503,
            json={"error": {"code": "spend_cap_reached"}},
            request=httpx.Request("POST", "http://x"),
        )
        import openai

        raise openai.APIStatusError("cap", response=resp, body={"code": "spend_cap_reached"})

    url = gateway()
    register(url)
    seed(redis, 3)
    w = make_worker(url)
    monkeypatch.setattr(w.llm.chat.completions, "create", capped)
    assert w.run() is Stop.SPEND_CAP
    assert pending(redis) == 1  # current task left for reclaim, not acked


def test_reclaims_dead_consumers_tasks(redis, gateway):
    url = gateway()
    register(url)
    seed(redis, 5)
    redis.xreadgroup("workers", "dead", {STREAM: ">"}, count=3)  # dies holding 3 tasks
    time.sleep(0.15)
    assert make_worker(url, min_idle_ms=100).run(exit_when_idle=True) is Stop.IDLE
    res = results(redis)
    assert len(res) == 5 and pending(redis) == 0
    assert sorted(v["attempts"] for v in res.values()) == [1, 1, 2, 2, 2]


def test_poison_task_gets_failed_result(redis, gateway):
    url = gateway()
    register(url)
    seed(redis, 1)
    ((_, [(entry_id, _)]),) = redis.xreadgroup("workers", "dead", {STREAM: ">"}, count=1)
    redis.xclaim(STREAM, "workers", "dead", 0, [entry_id], retrycount=5)
    time.sleep(0.15)
    make_worker(url, min_idle_ms=100).run(exit_when_idle=True)
    (res,) = results(redis).values()
    assert res["status"] == "failed" and res["attempts"] == 6
    assert pending(redis) == 0
    assert httpx.get(f"{url}/admin/swarms/{TEAM}/{SWARM}").json()["consumed"] == 0


def test_duplicate_attempt_counted_not_stored(redis, gateway):
    url = gateway()
    register(url)
    seed(redis, 2)
    redis.hset(
        RESULTS, "t-000001", json.dumps({"task_id": "t-000001", "status": "ok", "output": "first"})
    )
    make_worker(url).run(exit_when_idle=True)
    assert results(redis)["t-000001"]["output"] == "first"
    assert redis.hget(META, "dup_attempts") == "1"
    assert pending(redis) == 0


def test_provider_error_leaves_task_for_reclaim(redis, gateway):
    url = gateway(mock_error_rate=1.0)
    register(url)
    seed(redis, 3)
    assert make_worker(url).run(exit_when_idle=True) is Stop.IDLE
    assert results(redis) == {} and pending(redis) == 3


def test_unknown_swarm_backs_off_until_registered(redis, gateway):
    url = gateway()
    seed(redis, 2)
    threading.Timer(0.5, register, args=(url,)).start()
    assert make_worker(url).run(exit_when_idle=True) is Stop.IDLE
    assert len(results(redis)) == 2


def test_rate_limit_backs_off_and_retries(redis, gateway):
    url = gateway(mock_rate_limit_rps=5.0)
    register(url)
    seed(redis, 12)
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(lambda n: make_worker(url, f"w{n}").run(exit_when_idle=True), range(4)))
    assert len(results(redis)) == 12 and pending(redis) == 0


def test_bad_request_is_fatal(redis, gateway):
    url = gateway()
    # A team name the gateway rejects (not a DNS-1123 label) -> 400 bad_swarm.
    redis.xadd("as:Bad_Team:s1:tasks", {"task_id": "t-000001", "prompt": "p", "max_tokens": 8})
    with pytest.raises(Fatal):
        make_worker(url, team="Bad_Team").run(exit_when_idle=True)


def test_sigterm_finishes_current_task(redis, gateway):
    url = gateway(mock_latency_median_s=0.3)
    register(url)
    seed(redis, 10)
    w = make_worker(url)
    threading.Timer(0.4, w.request_stop).start()
    assert w.run() is Stop.SIGNAL
    done = len(results(redis))
    assert 1 <= done < 10 and pending(redis) == 0  # nothing left half-done


def test_usage_reported_in_self_report_mode(redis, gateway):
    url = gateway(budget_mode="self-report")
    register(url)
    seed(redis, 5)
    make_worker(url).run(exit_when_idle=True)
    b = httpx.get(f"{url}/admin/swarms/{TEAM}/{SWARM}").json()
    assert b["used"] == b["consumed"] > 0


def test_retry_past_min_idle_is_not_stolen(redis, gateway):
    """A task retried in-process for longer than MIN_IDLE_MS stays with its worker."""
    url = gateway()
    seed(redis, 1)
    a = make_worker(url, "a", min_idle_ms=300)
    thief = make_worker(url, "thief", min_idle_ms=300)
    threading.Timer(1.2, register, args=(url,)).start()  # 404 unknown_swarm for 1.2 s
    ta = threading.Thread(target=a.run, kwargs={"exit_when_idle": True})
    ta.start()
    time.sleep(0.1)
    assert thief.run(exit_when_idle=True) is Stop.IDLE  # finds nothing to reclaim
    ta.join(10)
    (res,) = results(redis).values()
    assert res["worker"] == "a" and res["attempts"] == 1
    assert redis.hget(META, "dup_attempts") is None


def test_client_timeout_leaves_task_for_reclaim(redis, gateway, monkeypatch):
    import openai

    url = gateway()
    register(url)
    seed(redis, 1)
    w = make_worker(url)
    calls = []

    def timeout(*a, **k):
        calls.append(1)
        raise openai.APITimeoutError(request=httpx.Request("POST", "http://x"))

    monkeypatch.setattr(w.llm.chat.completions, "create", timeout)
    assert w.run(exit_when_idle=True) is Stop.IDLE
    assert len(calls) == 1 and pending(redis) == 1  # no second, billed call


def test_malformed_entry_gets_failed_result(redis, gateway):
    url = gateway()
    register(url)
    seed(redis, 1)
    redis.xadd(STREAM, {"task_id": "t-bad", "prompt": "p", "max_tokens": "lots"})
    eid = redis.xadd(STREAM, {"prompt": "no id"})
    make_worker(url).run(exit_when_idle=True)
    res = results(redis)
    assert res["t-000001"]["status"] == "ok"
    assert res["t-bad"]["status"] == "failed" and res[eid]["status"] == "failed"
    assert pending(redis) == 0


def test_wrong_gateway_url_is_fatal(redis, gateway):
    url = gateway()
    register(url)
    seed(redis, 1)
    with pytest.raises(Fatal):
        make_worker(url + "/v1").run(exit_when_idle=True)  # plain FastAPI 404


def test_non_gateway_503_does_not_stop_worker(redis, gateway, monkeypatch):
    import openai

    url = gateway()
    register(url)
    seed(redis, 2)
    w = make_worker(url)

    def proxy_503(*a, **k):
        resp = httpx.Response(
            503, text="upstream connect error", request=httpx.Request("POST", "http://x")
        )
        raise openai.APIStatusError("proxy", response=resp, body=None)

    monkeypatch.setattr(w.llm.chat.completions, "create", proxy_503)
    assert w.run(exit_when_idle=True) is Stop.IDLE  # not SPEND_CAP
    assert pending(redis) == 2


def test_ensure_group_retries_connection_errors_at_startup(redis):
    """A new pod's first connections can be refused until NetworkPolicy admits its IP."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    w = make_worker("http://127.0.0.1:9")
    real = w.r.xgroup_create
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RedisConnectionError("Connection refused")
        return real(*a, **kw)

    w.r.xgroup_create = flaky
    w.ensure_group(sleep=lambda _s: None)
    assert calls["n"] == 3


def test_ensure_group_gives_up_after_timeout(redis):
    from redis.exceptions import ConnectionError as RedisConnectionError

    w = make_worker("http://127.0.0.1:9")

    def down(*a, **kw):
        raise RedisConnectionError("Connection refused")

    w.r.xgroup_create = down
    with pytest.raises(RedisConnectionError):
        w.ensure_group(connect_timeout_s=0, sleep=lambda _s: None)
