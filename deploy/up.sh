#!/usr/bin/env bash
# Build the images, push them to the k3d registry and apply the core services.
# Needs a cluster: infra/k3d/up.sh or infra/multipass/up.sh. The k3d one is:
#   k3d cluster create swarm --servers 1 --agents 2 --registry-create swarm-registry:0.0.0.0:5050 --wait
set -euo pipefail
cd "$(dirname "$0")/.."
CTX=${KUBE_CONTEXT:-k3d-swarm}

for c in gateway worker producer; do
  docker build -q -t "localhost:5050/as-$c:dev" "$c" >/dev/null
  docker push -q "localhost:5050/as-$c:dev" >/dev/null
  echo "pushed as-$c:dev"
done

kubectl --context "$CTX" apply -f deploy/core.yaml
kubectl --context "$CTX" -n swarm-system rollout restart deploy/gateway >/dev/null
kubectl --context "$CTX" -n swarm-system rollout status deploy/redis --timeout=120s
kubectl --context "$CTX" -n swarm-system rollout status deploy/gateway --timeout=120s
