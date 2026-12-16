#!/usr/bin/env bash
# The k3d cluster: create it or start it, then KEDA, images and the platform. Safe to rerun.
set -euo pipefail
cd "$(dirname "$0")/../.."
# Select k3d before anything else: k3d writes to whatever KUBECONFIG names, and this
# terminal may have the VMs selected.
CLUSTER_SETUP=1 source infra/k3d/env.sh
if k3d cluster get swarm >/dev/null 2>&1; then
  k3d cluster start swarm --wait
elif docker container inspect swarm-registry >/dev/null 2>&1; then
  # The registry already exists (infra/multipass/up.sh made it). k3d can only adopt its own.
  echo "a swarm-registry container already exists without a k3d cluster." >&2
  echo "Stop the VMs, run 'docker rm -f swarm-registry', then rerun this script." >&2
  exit 1
else
  k3d cluster create swarm --servers 1 --agents 2 \
    --registry-create swarm-registry:0.0.0.0:5050 --kubeconfig-update-default=false --wait
fi
(umask 077; k3d kubeconfig get swarm > "$KUBECONFIG")
kubectl wait --for=condition=Ready node --all --timeout=180s
# After a restart the nodes look Ready before they have rejoined; give them time to settle.
sleep 20
kubectl wait --for=condition=Ready node --all --timeout=180s
helm upgrade --install keda keda --repo https://kedacore.github.io/charts \
  -n keda --create-namespace --version 2.21.1 --wait --timeout 10m >/dev/null
deploy/up.sh
kubectl apply -f deploy/crd.yaml
for ns in kube-system keda swarm-system; do
  kubectl -n "$ns" wait --for=condition=Available deploy --all --timeout=180s >/dev/null
done
kubectl get nodes
