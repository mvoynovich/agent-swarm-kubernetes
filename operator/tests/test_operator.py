import pytest

from swarm_operator import manifests as m
from swarm_operator.phase import Observed, decide


def obs(total=10, done=0, exhausted=False):
    return Observed(total_tasks=total, done=done, exhausted=exhausted, consumed=0, agents=0)


@pytest.mark.parametrize(
    "current,o,expected",
    [
        (None, obs(total=None), "Pending"),
        ("Pending", obs(total=None), "Pending"),
        ("Pending", obs(), "Running"),
        ("Running", obs(done=9), "Running"),
        ("Running", obs(done=10), "Succeeded"),
        ("Running", obs(done=3, exhausted=True), "BudgetExceeded"),
        ("Running", obs(done=10, exhausted=True), "Succeeded"),  # done wins
        ("Succeeded", obs(done=0, exhausted=True), "Succeeded"),  # terminal is sticky
        ("BudgetExceeded", obs(done=10), "BudgetExceeded"),
    ],
)
def test_decide(current, o, expected):
    assert decide(current, o) == expected


def test_worker_deployment():
    d = m.worker_deployment("team-a", "research-a")
    c = d["spec"]["template"]["spec"]["containers"][0]
    env = {e["name"]: e.get("value") for e in c["env"]}
    assert d["metadata"] == {
        "name": "research-a-worker",
        "namespace": "team-a",
        "labels": d["spec"]["template"]["metadata"]["labels"],
    }
    assert d["spec"]["replicas"] == 0
    assert env["SWARM"] == "team-a/research-a"
    assert c["resources"]["requests"]["cpu"]  # needed by the CPU HPA arm


def test_scaled_object_matches_research():
    so = m.scaled_object("team-a", "research-a", 10)["spec"]
    assert (so["minReplicaCount"], so["maxReplicaCount"]) == (0, 10)
    assert (so["pollingInterval"], so["cooldownPeriod"]) == (5, 60)
    assert so["advanced"]["scalingModifiers"]["formula"] == "lag + pending"
    names = {t["name"]: t["metadata"] for t in so["triggers"]}
    assert names["lag"]["lagCount"] == "1" and "pendingEntriesCount" not in names["lag"]
    assert names["pending"]["pendingEntriesCount"] == "1"
    assert all(t["stream"] == "as:team-a:research-a:tasks" for t in names.values())
    assert so["advanced"]["horizontalPodAutoscalerConfig"]["behavior"] == m.HPA_BEHAVIOR


def test_cpu_hpa_same_behavior():
    h = m.cpu_hpa("team-a", "research-a", 10)["spec"]
    assert (h["minReplicas"], h["maxReplicas"]) == (1, 10)
    assert h["behavior"] == m.HPA_BEHAVIOR
    assert h["scaleTargetRef"]["name"] == "research-a-worker"
