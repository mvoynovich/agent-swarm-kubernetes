"""Thin helpers over kubectl and port-forwards for the experiment harness."""

from __future__ import annotations

import contextlib
import json
import socket
import subprocess
import time

CTX = "k3d-swarm"
SYSTEM_NS = "swarm-system"


def kubectl(*args: str, input: str | None = None, check: bool = True) -> str:
    p = subprocess.run(
        ["kubectl", "--context", CTX, *args], input=input, text=True, capture_output=True
    )
    if check and p.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout


def kjson(*args: str) -> dict:
    out = kubectl(*args, "-o", "json", check=False)
    return json.loads(out) if out.strip() else {}


def apply(manifest: dict) -> None:
    kubectl("apply", "-f", "-", input=json.dumps(manifest))


def ensure_namespace(ns: str) -> None:
    apply({"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": ns}})


# Every experiment knob on the gateway, at its baseline. set_gateway_env resets anything a
# harness doesn't pass, so one experiment's limits never leak into the next.
GATEWAY_BASELINE = {"MOCK_RATE_LIMIT_RPS": "0", "TEAM_RATE_LIMIT_RPS": "0"}


def set_gateway_env(**env: str) -> None:
    """Set gateway env vars (unlisted experiment knobs reset to GATEWAY_BASELINE); waits for the
    rollout only if something actually changed."""
    env = {**GATEWAY_BASELINE, **env}
    dep = kjson("-n", SYSTEM_NS, "get", "deploy/gateway")
    cur = {
        e["name"]: e.get("value")
        for e in dep["spec"]["template"]["spec"]["containers"][0].get("env", [])
    }
    if all(cur.get(k) == v for k, v in env.items()):
        return
    kubectl("-n", SYSTEM_NS, "set", "env", "deploy/gateway", *[f"{k}={v}" for k, v in env.items()])
    kubectl("-n", SYSTEM_NS, "rollout", "status", "deploy/gateway", "--timeout=120s")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def port_forward(service: str, port: int, ns: str = SYSTEM_NS):
    """Yield a local port forwarded to svc/<service>:<port>."""
    local = _free_port()
    p = subprocess.Popen(
        [
            "kubectl",
            "--context",
            CTX,
            "-n",
            ns,
            "port-forward",
            f"svc/{service}",
            f"{local}:{port}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 15
        while True:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", local)) == 0:
                    break
            if p.poll() is not None or time.time() > deadline:
                raise RuntimeError(f"port-forward to {service} failed")
            time.sleep(0.1)
        yield local
    finally:
        p.terminate()
        p.wait(5)
