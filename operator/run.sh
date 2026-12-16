#!/usr/bin/env bash
# Run the operator out-of-cluster: port-forward Redis and the gateway, then kopf. Uses the
# cluster this terminal has chosen (infra/*/env.sh), k3d by default.
set -euo pipefail
cd "$(dirname "$0")"
CTX=${KUBE_CONTEXT:-k3d-swarm}
RPORT=${OPERATOR_REDIS_PORT:-16379} GPORT=${OPERATOR_GATEWAY_PORT:-18000}
pids=()
trap '[ ${#pids[@]} -eq 0 ] || kill "${pids[@]}" 2>/dev/null || true; wait 2>/dev/null || true' EXIT
trap 'exit 130' INT TERM
for p in "$RPORT" "$GPORT"; do
  if nc -z localhost "$p" 2>/dev/null; then
    echo "port $p is already in use: is another operator running for $CTX?" >&2; exit 1
  fi
done
kubectl --context "$CTX" apply -f ../deploy/crd.yaml >/dev/null
# A port-forward ends when its pod restarts or the node drops, so keep reconnecting.
forward() {
  local c=
  trap 'kill "$c" 2>/dev/null; exit' TERM
  while :; do
    kubectl --context "$CTX" -n swarm-system port-forward "$1" "$2" >/dev/null 2>&1 & c=$!
    wait "$c" || true
    sleep 1
  done
}
forward svc/redis "$RPORT:6379" & pids+=($!)
forward svc/gateway "$GPORT:8000" & pids+=($!)
up=
for _ in $(seq 60); do
  if nc -z localhost "$RPORT" 2>/dev/null && nc -z localhost "$GPORT" 2>/dev/null; then up=1; break; fi
  sleep 1
done
[ -n "$up" ] || { echo "cannot reach Redis and the gateway on $CTX" >&2; exit 1; }
echo "operator on $CTX"
KUBE_CONTEXT=$CTX REDIS_URL=redis://localhost:$RPORT/0 GATEWAY_URL=http://localhost:$GPORT \
  uv run kopf run -m swarm_operator.handlers --all-namespaces --standalone & pids+=($!)
wait $!
