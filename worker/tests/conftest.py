import os
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from gateway.app import create_app
from gateway.config import Settings
from prometheus_client import CollectorRegistry
from redis import Redis

from worker.main import Config, Metrics, Worker

# Real Redis 7 and a real gateway (mock LLM) in-process. Default Redis: the throwaway
# container `docker run -d --rm --name as-test-redis -p 6390:6379 redis:7.4-alpine`, DB 14.
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6390/14")
TEAM, SWARM = "team-a", "s1"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def redis():
    r = Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    try:
        r.ping()
    except Exception:  # pragma: no cover
        pytest.skip(f"no Redis at {TEST_REDIS_URL}")
    r.flushdb()
    yield r
    r.flushdb()
    r.close()


@pytest.fixture
def gateway(redis):
    """Factory: start a gateway on a free port with the given mock settings; returns its URL."""
    servers = []

    def _start(**kw) -> str:
        base = dict(redis_url=TEST_REDIS_URL, mock_latency_median_s=0.02, mock_latency_sigma=0.2)
        s = Settings(**{**base, **kw})
        port = free_port()
        server = uvicorn.Server(
            uvicorn.Config(create_app(s), host="127.0.0.1", port=port, log_level="warning")
        )
        t = threading.Thread(target=server.run, daemon=True)
        t.start()
        deadline = time.time() + 10
        while not server.started:
            assert time.time() < deadline, "gateway did not start"
            time.sleep(0.02)
        servers.append((server, t))
        return f"http://127.0.0.1:{port}"

    yield _start
    for server, t in servers:
        server.should_exit = True
        t.join(5)


def register(url: str, limit: int = 1_000_000) -> None:
    r = httpx.put(f"{url}/admin/swarms/{TEAM}/{SWARM}", json={"token_limit": limit})
    assert r.status_code == 200, r.text


def seed(r: Redis, n: int, max_tokens: int = 64) -> None:
    stream = f"as:{TEAM}:{SWARM}:tasks"
    try:
        r.xgroup_create(stream, "workers", id="0", mkstream=True)
    except Exception:
        pass
    r.hset(f"as:{TEAM}:{SWARM}:meta", "total_tasks", n)
    for i in range(1, n + 1):
        r.xadd(
            stream,
            {
                "task_id": f"t-{i:06d}",
                "prompt": f"Summarize support ticket {i}",
                "max_tokens": max_tokens,
            },
        )


def make_worker(url: str, name: str = "w1", team: str = TEAM, **kw) -> Worker:
    cfg = Config(
        redis_url=TEST_REDIS_URL,
        gateway_url=url,
        team=team,
        swarm=SWARM,
        consumer=name,
        block_ms=200,
        **kw,
    )
    return Worker(cfg, metrics=Metrics(CollectorRegistry()), backoff_s=0.1)
