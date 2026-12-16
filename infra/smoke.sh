#!/usr/bin/env bash
# End-to-end check of whichever cluster this terminal has chosen: runs the operator and a
# 20-task mock swarm, and expects Succeeded with 20 results. About a minute.
set -euo pipefail
cd "$(dirname "$0")/.."
K="kubectl --context ${KUBE_CONTEXT:-k3d-swarm}"
echo "cluster: ${KUBE_CONTEXT:-k3d-swarm}"; $K get nodes
$K wait --for=condition=Ready node --all --timeout=60s >/dev/null
$K apply -f - >/dev/null <<'YAML'
apiVersion: v1
kind: Namespace
metadata:
  name: team-a
  labels: {swarms.csci6962.dev/tenant: "true", pod-security.kubernetes.io/enforce: restricted}
YAML
log=$(mktemp); operator/run.sh >"$log" 2>&1 & op=$!
cleanup() {
  $K -n team-a delete agentswarm smoke --ignore-not-found --timeout=60s >/dev/null 2>&1 || true
  kill "$op" 2>/dev/null || true; wait "$op" 2>/dev/null || true; rm -f "$log"
}
trap cleanup EXIT
for _ in $(seq 70); do
  grep -q '^operator on' "$log" && break
  kill -0 "$op" 2>/dev/null || break
  sleep 1
done
grep -q '^operator on' "$log" || { cat "$log"; echo "SMOKE FAILED: operator did not start" >&2; exit 1; }
# A leftover Succeeded swarm would pass without running anything.
$K -n team-a delete agentswarm smoke --ignore-not-found --timeout=90s
$K apply -f - <<'YAML'
apiVersion: swarms.csci6962.dev/v1
kind: AgentSwarm
metadata: {name: smoke, namespace: team-a}
spec: {goal: "Smoke test {i}", taskCount: 20, maxTokensPerTask: 256, maxAgents: 4, tokenBudget: 50000, llm: mock}
YAML
if ! $K -n team-a wait agentswarm/smoke --for=jsonpath='{.status.phase}'=Succeeded --timeout=180s; then
  tail -20 "$log"; echo "SMOKE FAILED" >&2; exit 1
fi
$K -n team-a get agentswarm smoke
n=$($K -n swarm-system exec deploy/redis -- redis-cli HLEN as:team-a:smoke:results | tr -d '\r')
[ "$n" = 20 ] && echo "SMOKE OK: $n/20 results" || { echo "SMOKE FAILED: $n/20 results" >&2; exit 1; }
