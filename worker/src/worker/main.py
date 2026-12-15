"""Agent worker loop (docs/design.md, "Worker loop").

One Task at a time: reclaim a stalled entry or read a new one, call the gateway, store the
Result with HSETNX, XACK, then report usage. Delivery is at-least-once; exactly one Result
is stored per Task.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum

import httpx
import openai
from prometheus_client import Counter, Histogram, start_http_server
from redis import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

log = logging.getLogger("worker")
GROUP = "workers"


@dataclass(frozen=True)
class Config:
    redis_url: str
    gateway_url: str
    team: str
    swarm: str
    consumer: str
    min_idle_ms: int = 60_000
    max_deliveries: int = 5
    block_ms: int = 2_000
    metrics_port: int = 9000

    @property
    def stream(self) -> str:
        return f"as:{self.team}:{self.swarm}:tasks"

    @property
    def results(self) -> str:
        return f"as:{self.team}:{self.swarm}:results"

    @property
    def meta(self) -> str:
        return f"as:{self.team}:{self.swarm}:meta"

    @property
    def x_swarm(self) -> str:
        return f"{self.team}/{self.swarm}"

    @classmethod
    def from_env(cls) -> Config:
        team, swarm = os.environ["SWARM"].split("/")
        return cls(
            redis_url=os.environ.get("REDIS_URL", "redis://localhost:6379/0"),
            gateway_url=os.environ.get("GATEWAY_URL", "http://localhost:8000").rstrip("/"),
            team=team,
            swarm=swarm,
            consumer=os.environ.get("POD_NAME") or socket.gethostname(),
            min_idle_ms=int(os.environ.get("MIN_IDLE_MS", 60_000)),
            max_deliveries=int(os.environ.get("MAX_DELIVERIES", 5)),
            metrics_port=int(os.environ.get("METRICS_PORT", 9000)),
        )


class Stop(Enum):
    """Why the loop ended."""

    SIGNAL = "signal"  # SIGTERM / SIGINT: finished the current task first
    BUDGET = "budget_exhausted"  # 402
    SPEND_CAP = "spend_cap_reached"  # 503
    IDLE = "idle"  # only with exit_when_idle (tests, harness)


class Fatal(Exception):
    """A 400 from the gateway: a bug or misconfiguration. Exit non-zero."""


class Metrics:
    def __init__(self, registry=None):
        kw = {"registry": registry} if registry is not None else {}
        labels = ["team", "swarm"]
        self.tasks = Counter("as_tasks", "Results stored", [*labels, "status"], **kw)
        self.latency = Histogram(
            "as_task_latency_seconds",
            "Per-task wall time inside the worker",
            labels,
            buckets=(0.25, 0.5, 1, 2, 3, 4, 6, 8, 12, 20, 30, 60, 120),
            **kw,
        )
        self.dups = Counter("as_dup_attempts", "Duplicate attempts", labels, **kw)


@dataclass
class Entry:
    entry_id: str
    fields: dict[str, str]
    deliveries: int


class Worker:
    def __init__(
        self,
        cfg: Config,
        redis: Redis | None = None,
        metrics: Metrics | None = None,
        backoff_s: float = 1.0,
    ):
        self.cfg = cfg
        self.r = redis or Redis.from_url(
            cfg.redis_url, decode_responses=True, socket_connect_timeout=2
        )  # bounded connect, so the startup retry window holds even if packets are dropped
        self.m = metrics or Metrics()
        self.backoff_s = backoff_s
        self.stopping = False
        self.claim_cursor = "0-0"
        # SDK retries off: the worker owns retry policy per the error table.
        self.llm = openai.OpenAI(
            api_key="unused",
            base_url=f"{cfg.gateway_url}/v1",
            max_retries=0,
            # Below MIN_IDLE_MS, so a slow call times out before another worker reclaims it.
            timeout=max(5.0, cfg.min_idle_ms / 1000 - 10),
            default_headers={"X-Swarm": cfg.x_swarm},
        )
        self.http = httpx.Client(
            base_url=cfg.gateway_url, timeout=10, headers={"X-Swarm": cfg.x_swarm}
        )

    # --- stream --------------------------------------------------------------

    def ensure_group(self, connect_timeout_s: float = 30.0, sleep=time.sleep) -> None:
        """Create the group. Retries connection errors for a while: a new pod's first packets
        can be refused until the cluster's NetworkPolicy controller admits its IP."""
        deadline = time.monotonic() + connect_timeout_s
        while True:
            try:
                self.r.xgroup_create(self.cfg.stream, GROUP, id="0", mkstream=True)
                return
            except ResponseError as e:
                if "BUSYGROUP" not in str(e):
                    raise
                return
            except (RedisConnectionError, RedisTimeoutError):
                if time.monotonic() >= deadline or self.stopping:
                    raise
                log.info("redis not reachable yet; retrying")
                sleep(0.5)

    def next_entry(self) -> Entry | None:
        """Reclaim a stalled entry first; otherwise block for a new one."""
        c = self.cfg
        cursor, claimed, _ = self.r.xautoclaim(
            c.stream, GROUP, c.consumer, c.min_idle_ms, start_id=self.claim_cursor, count=1
        )
        # Keep scanning the PEL across calls (each call only scans 10 x COUNT entries).
        self.claim_cursor = cursor if isinstance(cursor, str) else cursor.decode()
        claimed = [m for m in claimed if m and m[1] is not None]  # skip deleted entries
        if claimed:
            entry_id, fields = claimed[0]
            pend = self.r.xpending_range(c.stream, GROUP, min=entry_id, max=entry_id, count=1)
            deliveries = pend[0]["times_delivered"] if pend else 1
            return Entry(entry_id, fields, deliveries)
        res = self.r.xreadgroup(GROUP, c.consumer, {c.stream: ">"}, count=1, block=c.block_ms)
        if not res:
            return None
        entry_id, fields = res[0][1][0]
        return Entry(entry_id, fields, 1)

    # --- one task ------------------------------------------------------------

    def store(self, e: Entry, result: dict) -> None:
        """HSETNX the Result, count a Duplicate attempt if one exists, then XACK."""
        c = self.cfg
        task_id = e.fields["task_id"]
        if not self.r.hsetnx(c.results, task_id, json.dumps(result)):
            self.r.hincrby(c.meta, "dup_attempts", 1)
            self.m.dups.labels(c.team, c.swarm).inc()
        self.r.xack(c.stream, GROUP, e.entry_id)

    def result(self, e: Entry, status: str, output: str = "", pt: int = 0, ct: int = 0) -> dict:
        return {
            "task_id": e.fields["task_id"],
            "status": status,
            "output": output,
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "worker": self.cfg.consumer,
            "attempts": e.deliveries,
            "finished_at": datetime.now(UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
        }

    def keep(self, e: Entry) -> bool:
        """Reset the entry's idle time while retrying in-process, so it isn't reclaimed
        mid-retry. False if another worker has taken it over."""
        c = self.cfg
        return bool(self.r.xclaim(c.stream, GROUP, c.consumer, 0, [e.entry_id], justid=True))

    def backoff(self, e: Entry, retry_after: str | None = None) -> Stop | None:
        """Sleep before retrying the same entry. Returns a Stop or None to keep retrying."""
        try:
            delay = float(retry_after) if retry_after else self.backoff_s
        except ValueError:
            delay = self.backoff_s
        time.sleep(delay)
        if self.stopping:
            return Stop.SIGNAL  # un-acked: reclaimed by another worker
        return None

    def handle(self, e: Entry) -> Stop | None:
        c = self.cfg
        t0 = time.perf_counter()
        f = e.fields
        try:
            if not f.get("task_id") or "prompt" not in f:
                raise ValueError("missing task_id or prompt")
            max_tokens = int(f.get("max_tokens", 256))
        except (ValueError, TypeError) as err:
            log.error("malformed entry %s: %s", e.entry_id, err)
            e.fields = {**f, "task_id": f.get("task_id") or e.entry_id}
            self.store(e, self.result(e, "failed", output=f"malformed task: {err}"))
            self.m.tasks.labels(c.team, c.swarm, "failed").inc()
            return None
        if e.deliveries > c.max_deliveries:
            log.warning("poison task %s after %d deliveries", e.fields.get("task_id"), e.deliveries)
            self.store(e, self.result(e, "failed", output="poison: delivery limit exceeded"))
            self.m.tasks.labels(c.team, c.swarm, "failed").inc()
            return None

        while True:
            try:
                resp = self.llm.chat.completions.create(
                    model="any",
                    messages=[{"role": "user", "content": f["prompt"]}],
                    max_tokens=max_tokens,
                )
                break
            except openai.APIStatusError as err:
                # Branch on the gateway's error code, not just the status: a proxy's 503 or
                # a wrong URL's 404 must not look like the spend cap or an unknown swarm.
                status, code = err.status_code, getattr(err, "code", None)
                if status == 402 and code == "budget_exhausted":
                    return Stop.BUDGET
                if status == 503 and code == "spend_cap_reached":
                    return Stop.SPEND_CAP
                if status == 429 or (status == 404 and code == "unknown_swarm"):
                    if not self.keep(e):
                        return None  # another worker took it over
                    stop = self.backoff(e, err.response.headers.get("retry-after"))
                    if stop:
                        return stop
                    continue
                if status in (400, 404):
                    raise Fatal(f"gateway rejected request ({status} {code}): {err}") from err
                # 502 and anything unexpected: leave un-acked; it will be reclaimed.
                log.warning(
                    "task %s: gateway %d %s, leaving for reclaim", f["task_id"], status, code
                )
                return None
            except openai.APITimeoutError:
                # The gateway may still be running the call: don't make a second, billed
                # call. Leave the entry for reclaim.
                log.warning("task %s: gateway call timed out, leaving for reclaim", f["task_id"])
                return None
            except openai.APIConnectionError:
                log.warning("gateway unreachable; retrying")
                if not self.keep(e):
                    return None
                stop = self.backoff(e)
                if stop:
                    return stop
                continue

        u = resp.usage
        pt, ct = (u.prompt_tokens, u.completion_tokens) if u else (0, 0)
        text = resp.choices[0].message.content if resp.choices else ""
        self.store(e, self.result(e, "ok", text or "", pt, ct))
        self.m.tasks.labels(c.team, c.swarm, "ok").inc()
        self.m.latency.labels(c.team, c.swarm).observe(time.perf_counter() - t0)
        self.report_usage(e.fields["task_id"], pt, ct)
        return None

    def report_usage(self, task_id: str, pt: int, ct: int) -> None:
        try:
            self.http.post(
                "/v1/usage", json={"task_id": task_id, "prompt_tokens": pt, "completion_tokens": ct}
            )
        except httpx.HTTPError as err:  # best effort: only self-report mode uses it
            log.warning("usage report for %s failed: %s", task_id, err)

    # --- loop ----------------------------------------------------------------

    def run(self, exit_when_idle: bool = False) -> Stop:
        self.ensure_group()
        while not self.stopping:
            e = self.next_entry()
            if e is None:
                if exit_when_idle:
                    return Stop.IDLE
                continue
            stop = self.handle(e)
            if stop is not None:
                log.info("stopping: %s", stop.value)
                return stop
        return Stop.SIGNAL

    def request_stop(self, *_):
        log.info("signal received: finishing current task")
        self.stopping = True


def main() -> None:  # pragma: no cover
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = Config.from_env()
    start_http_server(cfg.metrics_port)
    w = Worker(cfg)
    signal.signal(signal.SIGTERM, w.request_stop)
    signal.signal(signal.SIGINT, w.request_stop)
    try:
        stop = w.run()
    except Fatal as err:
        log.error("%s", err)
        raise SystemExit(2) from err
    log.info("exiting: %s", stop.value)
    raise SystemExit(0)
