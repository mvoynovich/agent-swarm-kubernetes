"""Manifests the operator owns: worker Deployment, KEDA ScaledObject, and (Experiment 1's
baseline arm) a CPU HPA. Pure functions, shared with the experiment harness so both
autoscaling arms run the exact same worker spec.
"""

from __future__ import annotations

import os

WORKER_IMAGE = os.environ.get("WORKER_IMAGE", "swarm-registry:5000/as-worker:dev")
# In-cluster addresses the *workers* use (the operator itself goes through port-forwards).
WORKER_REDIS_URL = os.environ.get("WORKER_REDIS_URL", "redis://redis.swarm-system:6379/0")
WORKER_GATEWAY_URL = os.environ.get("WORKER_GATEWAY_URL", "http://gateway.swarm-system:8000")
KEDA_REDIS_ADDRESS = os.environ.get("KEDA_REDIS_ADDRESS", "redis.swarm-system:6379")

# Shared by both Experiment 1 arms (docs/design.md, #40): fast scale-down for ~5 min runs.
HPA_BEHAVIOR = {
    "scaleDown": {
        "stabilizationWindowSeconds": 30,
        "policies": [{"type": "Percent", "value": 100, "periodSeconds": 15}],
    },
}


# Every worker pod: non-root (the images run as uid 10001), no privilege escalation, no
# capabilities, read-only root filesystem, default seccomp profile.
ROLE_LABEL = {"swarms.csci6962.dev/role": "worker"}  # the swarm-system NetworkPolicy allows it
POD_SECURITY = {
    "runAsNonRoot": True,
    "runAsUser": 10001,
    "runAsGroup": 10001,
    "seccompProfile": {"type": "RuntimeDefault"},
}
CONTAINER_SECURITY = {
    "allowPrivilegeEscalation": False,
    "readOnlyRootFilesystem": True,
    "capabilities": {"drop": ["ALL"]},
}


def worker_name(swarm: str) -> str:
    return f"{swarm}-worker"


def stream(team: str, swarm: str) -> str:
    return f"as:{team}:{swarm}:tasks"


def worker_deployment(team: str, swarm: str, replicas: int = 0) -> dict:
    labels = {"app": worker_name(swarm), "swarms.csci6962.dev/swarm": swarm, **ROLE_LABEL}
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": worker_name(swarm), "namespace": team, "labels": labels},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": {"app": worker_name(swarm)}},
            "template": {
                "metadata": {"labels": labels},
                "spec": {
                    "terminationGracePeriodSeconds": 30,
                    "securityContext": POD_SECURITY,
                    # Agents run on the agent nodes; Redis and the gateway own the server.
                    "affinity": {
                        "nodeAffinity": {
                            "requiredDuringSchedulingIgnoredDuringExecution": {
                                "nodeSelectorTerms": [
                                    {
                                        "matchExpressions": [
                                            {
                                                "key": "node-role.kubernetes.io/control-plane",
                                                "operator": "DoesNotExist",
                                            }
                                        ]
                                    }
                                ]
                            }
                        }
                    },
                    # Spread across the agent nodes (Experiment 4). Honor taints so a
                    # stopped (NotReady) node is left out of the skew calculation.
                    "topologySpreadConstraints": [
                        {
                            "maxSkew": 1,
                            "topologyKey": "kubernetes.io/hostname",
                            "whenUnsatisfiable": "DoNotSchedule",
                            "nodeTaintsPolicy": "Honor",
                            "labelSelector": {"matchLabels": {"app": worker_name(swarm)}},
                        }
                    ],
                    "containers": [
                        {
                            "name": "worker",
                            "image": WORKER_IMAGE,
                            "imagePullPolicy": "Always",
                            "securityContext": CONTAINER_SECURITY,
                            "env": [
                                {"name": "REDIS_URL", "value": WORKER_REDIS_URL},
                                {"name": "GATEWAY_URL", "value": WORKER_GATEWAY_URL},
                                {"name": "SWARM", "value": f"{team}/{swarm}"},
                                {
                                    "name": "POD_NAME",
                                    "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}},
                                },
                            ],
                            "ports": [{"name": "metrics", "containerPort": 9000}],
                            # CPU requests are needed by the CPU-HPA baseline arm.
                            "resources": {
                                "requests": {"cpu": "50m", "memory": "48Mi"},
                                "limits": {"memory": "160Mi"},
                            },
                        }
                    ],
                },
            },
        },
    }


def scaled_object(team: str, swarm: str, max_agents: int) -> dict:
    """KEDA: one agent per waiting + in-flight task (lag + pending), 0..maxAgents (#40)."""
    base = {
        "address": KEDA_REDIS_ADDRESS,
        "stream": stream(team, swarm),
        "consumerGroup": "workers",
    }
    return {
        "apiVersion": "keda.sh/v1alpha1",
        "kind": "ScaledObject",
        "metadata": {"name": swarm, "namespace": team},
        "spec": {
            "scaleTargetRef": {"name": worker_name(swarm)},
            "minReplicaCount": 0,
            "maxReplicaCount": max_agents,
            "pollingInterval": 5,
            "cooldownPeriod": 60,
            "advanced": {
                "horizontalPodAutoscalerConfig": {"behavior": HPA_BEHAVIOR},
                "scalingModifiers": {
                    "formula": "lag + pending",
                    "target": "1",
                    "metricType": "AverageValue",
                },
            },
            "triggers": [
                {"type": "redis-streams", "name": "lag", "metadata": {**base, "lagCount": "1"}},
                {
                    "type": "redis-streams",
                    "name": "pending",
                    "metadata": {**base, "pendingEntriesCount": "1"},
                },
            ],
        },
    }


def cpu_hpa(team: str, swarm: str, max_agents: int, target_utilization: int = 50) -> dict:
    """Experiment 1 baseline: a plain CPU HPA (cannot go below 1 replica)."""
    return {
        "apiVersion": "autoscaling/v2",
        "kind": "HorizontalPodAutoscaler",
        "metadata": {"name": swarm, "namespace": team},
        "spec": {
            "scaleTargetRef": {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "name": worker_name(swarm),
            },
            "minReplicas": 1,
            "maxReplicas": max_agents,
            "metrics": [
                {
                    "type": "Resource",
                    "resource": {
                        "name": "cpu",
                        "target": {"type": "Utilization", "averageUtilization": target_utilization},
                    },
                }
            ],
            "behavior": HPA_BEHAVIOR,
        },
    }
