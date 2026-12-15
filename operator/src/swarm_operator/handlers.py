"""kopf operator for AgentSwarm (docs/design.md, "Operator and AgentSwarm").

Runs out-of-cluster:  REDIS_URL=... GATEWAY_URL=... kopf run -m swarm_operator.handlers -A
REDIS_URL and GATEWAY_URL are what the *operator* uses (typically kubectl port-forwards);
the workers get the in-cluster addresses from manifests.py.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime

import httpx
import kopf
import kubernetes
from kubernetes.client.rest import ApiException
from producer.seed import ensure_group, seed
from redis import Redis

from . import manifests as m
from .phase import TERMINAL, Observed, decide

GROUP, VERSION, PLURAL = "swarms.csci6962.dev", "v1", "agentswarms"
TIMER_S = 5.0

_redis: Redis | None = None
_gw: httpx.Client | None = None


def redis() -> Redis:
    global _redis
    if _redis is None:
        _redis = Redis.from_url(
            os.environ.get("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True
        )
    return _redis


def gateway() -> httpx.Client:
    global _gw
    if _gw is None:
        _gw = httpx.Client(
            base_url=os.environ.get("GATEWAY_URL", "http://localhost:8000"), timeout=10
        )
    return _gw


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@kopf.on.startup()
def startup(settings: kopf.OperatorSettings, **_):
    try:
        kubernetes.config.load_incluster_config()
    except kubernetes.config.ConfigException:
        kubernetes.config.load_kube_config(context=os.environ.get("KUBE_CONTEXT"))
    settings.persistence.finalizer = f"{GROUP}/cleanup"
    settings.posting.level = 20  # INFO events on the AgentSwarm


def _create(api_call, *args) -> None:
    """Create, tolerating 'already exists' (handlers can be retried)."""
    try:
        api_call(*args)
    except ApiException as e:
        if e.status != 409:
            raise


@kopf.on.create(GROUP, VERSION, PLURAL)
def create(spec, name, namespace, body, patch, **_):
    team, swarm = namespace, name
    # 1. Budget (the gateway is the only writer of budget keys). Only PUT when absent: a PUT
    # replaces the budget, and kopf retries this handler after any later failure.
    st = gateway().get(f"/admin/swarms/{team}/{swarm}").status_code
    if st not in (200, 404):
        raise kopf.TemporaryError(f"gateway: {st}", delay=5)
    if st == 404:
        r = gateway().put(
            f"/admin/swarms/{team}/{swarm}",
            json={"token_limit": spec["tokenBudget"], "llm": spec.get("llm", "mock")},
        )
        if r.status_code >= 400:
            raise kopf.PermanentError(f"gateway refused the budget: {r.text}")

    # 2. Owned resources, garbage-collected with the AgentSwarm.
    dep = m.worker_deployment(team, swarm)
    so = m.scaled_object(team, swarm, spec["maxAgents"])
    kopf.adopt(dep, owner=body)
    kopf.adopt(so, owner=body)
    _create(kubernetes.client.AppsV1Api().create_namespaced_deployment, team, dep)
    _create(
        kubernetes.client.CustomObjectsApi().create_namespaced_custom_object,
        "keda.sh",
        "v1alpha1",
        team,
        "scaledobjects",
        so,
    )

    # 3. Seeding (idempotent across operator restarts).
    if spec.get("taskCount"):
        seed(
            redis(),
            team,
            swarm,
            spec["goal"],
            spec["taskCount"],
            max_tokens=spec.get("maxTokensPerTask", 256),
        )
    else:
        ensure_group(redis(), m.stream(team, swarm))
    patch.status["phase"] = "Pending"


@kopf.on.field(GROUP, VERSION, PLURAL, field="spec.maxAgents")
def max_agents_changed(old, new, name, namespace, status, **_):
    if old is None or status.get("phase") in TERMINAL:
        return
    try:
        kubernetes.client.CustomObjectsApi().patch_namespaced_custom_object(
            "keda.sh",
            "v1alpha1",
            namespace,
            "scaledobjects",
            name,
            {"spec": {"maxReplicaCount": new}},
        )
    except ApiException as e:
        if e.status != 404:
            raise


def observe(team: str, swarm: str) -> Observed:
    r = redis()
    total = r.hget(f"as:{team}:{swarm}:meta", "total_tasks")
    budget = gateway().get(f"/admin/swarms/{team}/{swarm}")
    b = budget.json() if budget.status_code == 200 else {}
    try:
        d = kubernetes.client.AppsV1Api().read_namespaced_deployment(m.worker_name(swarm), team)
        agents = d.status.replicas or 0
    except ApiException:
        agents = 0
    return Observed(
        total_tasks=int(total) if total is not None else None,
        done=r.hlen(f"as:{team}:{swarm}:results"),
        exhausted=bool(b.get("exhausted")),
        consumed=int(b.get("consumed", 0)),
        agents=agents,
    )


def _ignore_404(call, *args) -> None:
    try:
        call(*args)
    except ApiException as e:
        if e.status != 404:
            raise


def stop_swarm(team: str, swarm: str) -> None:
    """No more agents: delete the autoscaler (KEDA ScaledObject, or the Experiment 1 CPU HPA
    of the same name), then scale the workers to 0."""
    _ignore_404(
        kubernetes.client.CustomObjectsApi().delete_namespaced_custom_object,
        "keda.sh",
        "v1alpha1",
        team,
        "scaledobjects",
        swarm,
    )
    _ignore_404(
        kubernetes.client.AutoscalingV2Api().delete_namespaced_horizontal_pod_autoscaler,
        swarm,
        team,
    )
    try:
        kubernetes.client.AppsV1Api().patch_namespaced_deployment_scale(
            m.worker_name(swarm), team, {"spec": {"replicas": 0}}
        )
    except ApiException as e:
        if e.status != 404:
            raise


@kopf.timer(
    GROUP,
    VERSION,
    PLURAL,
    interval=TIMER_S,
    idle=0,
    when=lambda status, **_: status.get("phase") not in TERMINAL,
)
def status_timer(name, namespace, status, patch, body, **_):
    obs = observe(namespace, name)
    phase = decide(status.get("phase"), obs)
    patch.status.update(
        {
            "phase": phase,
            "tasksTotal": obs.total_tasks or 0,
            "tasksDone": obs.done,
            "tokensUsed": obs.consumed,
            "agents": obs.agents,
        }
    )
    if phase != "Pending" and not status.get("startedAt"):
        patch.status["startedAt"] = now()
    message = spend_cap_message()
    if message != status.get("message"):
        patch.status["message"] = message
    if phase in TERMINAL:
        stop_swarm(namespace, name)
        patch.status["finishedAt"] = now()
        patch.status["agents"] = 0
        kopf.info(
            body,
            reason=phase,
            message=f"{obs.done}/{obs.total_tasks} tasks, {obs.consumed} tokens",
        )


def spend_cap_message() -> str | None:
    """design.md: when the spend cap is reached the swarm stays Running, with a message."""
    try:
        s = gateway().get("/admin/spend").json()
    except (httpx.HTTPError, ValueError):
        return None
    if s.get("spend_usd", 0) >= s.get("cap_usd", float("inf")):
        return "live-provider spend cap reached; live calls are refused"
    return None


def workers_running(team: str, swarm: str) -> int:
    pods = kubernetes.client.CoreV1Api().list_namespaced_pod(
        team, label_selector=f"app={m.worker_name(swarm)}"
    )
    return len(pods.items)


@kopf.on.delete(GROUP, VERSION, PLURAL)
def delete(name, namespace, **_):
    """Finalizer: stop the workers, wait until none is left (a terminating worker still
    finishes its task and would recreate keys), then clear the budget and Redis keys."""
    stop_swarm(namespace, name)
    n = workers_running(namespace, name)
    if n:
        raise kopf.TemporaryError(f"waiting for {n} worker pod(s) to stop", delay=5)
    r = gateway().delete(f"/admin/swarms/{namespace}/{name}")
    if r.status_code >= 500:
        raise kopf.TemporaryError(f"gateway: {r.status_code}", delay=5)
    redis().delete(*(f"as:{namespace}:{name}:{k}" for k in ("tasks", "results", "meta")))
