"""Live-LLM validation (#35): does the mock behave like a real model?

Part A sends the same N prompts through the gateway twice, once to a mock budget and once to a
live one, and records per-call latency and token counts. Part B is the end-to-end check: an
AgentSwarm with `llm: live` run by the operator (start `operator/run.sh` first).

Spend guard: before any part runs, the gateway's platform cap is lowered to SPEND_CAP_USD and
the harness refuses to start if the live spend counter is already at it. Each part's numbers,
start time and image digests are kept under part_a / part_b in results.json; rerunning one
part replaces only that part.
"""

from __future__ import annotations

import asyncio
import json
import random
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

from experiments.cluster import image_digests, kjson, kubectl, port_forward, set_gateway_env

TEAM = "team-a"
N = 40
CONCURRENCY = 4
MAX_TOKENS = 256
SPEND_CAP_USD = "1"

_PRODUCTS = ["billing portal", "mobile app", "data export", "SSO login", "search", "webhooks"]
_SYMPTOMS = [
    "times out after 30 seconds",
    "shows a blank page",
    "charges the card twice",
    "drops the last row of the CSV",
    "returns a 500 error",
    "logs the user out at random",
    "sends duplicate notifications",
    "ignores the date filter",
]
_CONTEXT = [
    "It started after Tuesday's release.",
    "Only customers on the EU region are affected.",
    "The customer has retried three times.",
    "It happens on Chrome but not Firefox.",
    "Our largest account escalated it twice.",
]


def prompts(n: int, seed: int = 35) -> list[str]:
    """n synthetic support tickets; the same list for mock and live."""
    rng = random.Random(seed)
    out = []
    for i in range(1, n + 1):
        ctx = " ".join(rng.sample(_CONTEXT, rng.randint(1, 3)))
        out.append(
            f"Support ticket #{i}: The {rng.choice(_PRODUCTS)} {rng.choice(_SYMPTOMS)}. {ctx} "
            "Summarize the likely root cause and the next step in two or three sentences."
        )
    return out


async def _one(c: httpx.AsyncClient, swarm: str, i: int, prompt: str) -> dict:
    t0 = time.perf_counter()
    r = await c.post(
        "/v1/chat/completions",
        headers={"X-Swarm": f"{TEAM}/{swarm}"},
        json={"messages": [{"role": "user", "content": prompt}], "max_tokens": MAX_TOKENS},
    )
    dt = time.perf_counter() - t0
    row = {"i": i, "status": r.status_code, "latency_s": round(dt, 4)}
    if r.status_code == 200:
        d = r.json()
        row |= {
            "model": d["model"],
            "prompt_tokens": d["usage"]["prompt_tokens"],
            "completion_tokens": d["usage"]["completion_tokens"],
            "finish_reason": d["choices"][0]["finish_reason"],
        }
    else:
        row["error"] = r.text[:200]
    return row


async def _batch(c: httpx.AsyncClient, swarm: str, ps: list[str]) -> list[dict]:
    sem = asyncio.Semaphore(CONCURRENCY)

    async def go(i: int, p: str) -> dict:
        async with sem:
            return await _one(c, swarm, i, p)

    return list(await asyncio.gather(*(go(i, p) for i, p in enumerate(ps, 1))))


def _summary(rows: list[dict]) -> dict:
    ok = [r for r in rows if r["status"] == 200]
    lat = sorted(r["latency_s"] for r in ok)
    ct = [r["completion_tokens"] for r in ok]
    pt = [r["prompt_tokens"] for r in ok]

    def q(xs: list[float], p: float) -> float | None:
        return round(xs[min(len(xs) - 1, int(p * len(xs)))], 3) if xs else None

    return {
        "calls": len(rows),
        "ok": len(ok),
        "errors": len(rows) - len(ok),
        "latency_p50_s": q(lat, 0.5),
        "latency_p95_s": q(lat, 0.95),
        "completion_tokens_median": statistics.median(ct) if ct else None,
        "completion_tokens_mean": round(statistics.fmean(ct), 1) if ct else None,
        "prompt_tokens_median": statistics.median(pt) if pt else None,
        "truncated_at_max_tokens": sum(r["finish_reason"] == "length" for r in ok),
    }


def _spend(port: int) -> dict:
    return httpx.get(f"http://127.0.0.1:{port}/admin/spend", timeout=30).json()


def guard() -> dict:
    """Lower the platform cap and refuse to start if live spend is already at it. Runs once,
    before the parts run; the gateway itself enforces the cap on every call."""
    set_gateway_env(SPEND_CAP_USD=SPEND_CAP_USD)
    with port_forward("gateway", 8000) as port:
        before = _spend(port)
    if before["spend_usd"] >= float(SPEND_CAP_USD):
        raise SystemExit(f"live spend {before} already at the cap; not starting")
    return before


def part_a(out: Path) -> dict:
    """Same prompts through the gateway to mock and to live."""
    ps = prompts(N)
    res: dict = {"n": N, "concurrency": CONCURRENCY, "max_tokens": MAX_TOKENS}
    swarms = (("val-mock", "mock"), ("val-live", "live"))
    with port_forward("gateway", 8000) as port:
        before = _spend(port)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=30) as h:
            try:
                for swarm, llm in swarms:
                    r = h.put(
                        f"/admin/swarms/{TEAM}/{swarm}", json={"token_limit": 10**6, "llm": llm}
                    )
                    r.raise_for_status()

                async def both() -> tuple[list[dict], list[dict]]:
                    async with httpx.AsyncClient(
                        base_url=f"http://127.0.0.1:{port}", timeout=90
                    ) as c:
                        return await _batch(c, "val-mock", ps), await _batch(c, "val-live", ps)

                mock_rows, live_rows = asyncio.run(both())
            finally:
                for swarm, _ in swarms:
                    h.delete(f"/admin/swarms/{TEAM}/{swarm}")
        after = _spend(port)
    res |= {
        "live_provider": next((r["model"] for r in live_rows if "model" in r), None),
        "spend_before_usd": before["spend_usd"],
        "spend_after_usd": after["spend_usd"],
        "spend_this_run_usd": round(after["spend_usd"] - before["spend_usd"], 6),
        "cap_usd": after["cap_usd"],
        "mock": _summary(mock_rows),
        "live": _summary(live_rows),
    }
    (out / "calls.json").write_text(json.dumps({"mock": mock_rows, "live": live_rows}, indent=1))
    return res


SWARM = "live-demo"


def part_b(out: Path, tasks: int = 20, agents: int = 4, timeout_s: int = 300) -> dict:
    """An AgentSwarm with llm: live, end to end through the operator."""
    kubectl("-n", TEAM, "delete", "agentswarm", SWARM, "--ignore-not-found", "--wait=true")
    manifest = {
        "apiVersion": "swarms.csci6962.dev/v1",
        "kind": "AgentSwarm",
        "metadata": {"name": SWARM, "namespace": TEAM},
        "spec": {
            "goal": "Support ticket #{i}: the data export drops the last row of the CSV. "
            "Summarize the likely root cause and the next step in two sentences.",
            "taskCount": tasks,
            "maxAgents": agents,
            "tokenBudget": 200_000,
            "maxTokensPerTask": MAX_TOKENS,
            "llm": "live",
        },
    }
    with port_forward("gateway", 8000) as port:
        before = _spend(port)
    kubectl("apply", "-f", "-", input=json.dumps(manifest))
    t0 = time.time()
    trace = []
    st: dict = {}
    while time.time() - t0 < timeout_s:
        st = kjson("-n", TEAM, "get", "agentswarm", SWARM).get("status", {})
        trace.append({"t": round(time.time() - t0, 1), **st})
        if st.get("phase") in ("Succeeded", "BudgetExceeded"):
            break
        time.sleep(2)
    (out / "swarm_status.json").write_text(json.dumps(trace, indent=1))
    wall = round(time.time() - t0, 1)
    kubectl("-n", TEAM, "delete", "agentswarm", SWARM, "--wait=true")
    with port_forward("gateway", 8000) as port:
        after = _spend(port)
    return {
        "tasks": tasks,
        "max_agents": agents,
        "phase": st.get("phase"),
        "tasks_done": st.get("tasksDone"),
        "tokens_used": st.get("tokensUsed"),
        "wall_s": wall,
        "spend_this_run_usd": round(after["spend_usd"] - before["spend_usd"], 6),
        "peak_agents": max((s.get("agents") or 0) for s in trace) if trace else 0,
    }


PARTS = ("a", "b", "ab")


def run(out_root: Path, parts: str = "ab") -> dict:
    """Run the parts asked for and merge them into results.json, so `live b` keeps part a."""
    if parts not in PARTS:
        raise SystemExit(f"live: parts must be one of {PARTS}, not {parts!r}")
    out = out_root / "live"
    out.mkdir(parents=True, exist_ok=True)
    f = out / "results.json"
    res: dict = json.loads(f.read_text()) if f.exists() else {}
    started = datetime.now(UTC).isoformat(timespec="seconds")
    guard()
    for part, fn in (("a", part_a), ("b", part_b)):
        if part in parts:
            r = fn(out)
            r["started"] = started
            r["images"] = image_digests()
            res[f"part_{part}"] = r
            print(json.dumps(r, indent=1))
    with port_forward("gateway", 8000) as port:
        res["spend_total_usd"] = _spend(port)
    res.pop("started", None)
    res.pop("images", None)
    f.write_text(json.dumps(res, indent=1))
    return res
