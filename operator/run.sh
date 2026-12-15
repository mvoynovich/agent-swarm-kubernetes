#!/usr/bin/env bash
# Run the operator out-of-cluster against k3d: port-forward Redis and the gateway, then kopf.
set -euo pipefail
cd "$(dirname "$0")"
CTX=${KUBE_CONTEXT:-k3d-swarm}
kubectl --context "$CTX" apply -f ../deploy/crd.yaml >/dev/null
kubectl --context "$CTX" -n swarm-system port-forward svc/redis 16379:6379 >/dev/null 2>&1 &
PF1=$!
kubectl --context "$CTX" -n swarm-system port-forward svc/gateway 18000:8000 >/dev/null 2>&1 &
PF2=$!
trap 'kill $PF1 $PF2 2>/dev/null' EXIT
sleep 2
KUBE_CONTEXT=$CTX REDIS_URL=redis://localhost:16379/0 GATEWAY_URL=http://localhost:18000 \
  exec uv run kopf run -m swarm_operator.handlers --all-namespaces --standalone
