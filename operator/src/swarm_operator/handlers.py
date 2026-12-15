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
    # 1. Budget (the gateway is the only writer of budget keys).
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


def stop_swarm(team: str, swarm: str) -> None:
    """Terminal phase: no more agents. Delete the ScaledObject, then scale to 0."""
    try:
        kubernetes.client.CustomObjectsApi().delete_namespaced_custom_object(
            "keda.sh", "v1alpha1", team, "scaledobjects", swarm
        )
    except ApiException as e:
        if e.status != 404:
            raise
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
def status_timer(name, namespace, status, patch, **_):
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
    if phase == "Running" and not status.get("startedAt"):
        patch.status["startedAt"] = now()
    if phase in TERMINAL:
        stop_swarm(namespace, name)
        patch.status["finishedAt"] = now()
        patch.status["agents"] = 0
        kopf.info(
            patch,
            reason=phase,
            message=f"{obs.done}/{obs.total_tasks} tasks, {obs.consumed} tokens",
        )


@kopf.on.delete(GROUP, VERSION, PLURAL)
def delete(name, namespace, **_):
    """Finalizer: clear the gateway budget and the swarm's Redis keys."""
    gateway().delete(f"/admin/swarms/{namespace}/{name}")
    redis().delete(*(f"as:{namespace}:{name}:{k}" for k in ("tasks", "results", "meta")))
