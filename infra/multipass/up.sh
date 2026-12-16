#!/usr/bin/env bash
# k3s on three Multipass VMs (Ubuntu 24.04): one server, two agents, then KEDA and the
# platform. Safe to rerun. Uses the same registry as the k3d cluster (localhost:5050) and
# the images already in it, so both clusters run the same builds. Starts the registry and
# builds the images if they are missing; k3d itself is not needed.
set -euo pipefail
cd "$(dirname "$0")/../.."
CLUSTER_SETUP=1 source infra/multipass/env.sh
K3S_VERSION=${K3S_VERSION:-v1.36.4+k3s1}   # same version as the k3d cluster
CPUS=${CPUS:-2} MEM=${MEM:-2G} DISK=${DISK:-10G}
SERVER=swarm-server AGENTS=(swarm-agent-0 swarm-agent-1)

ip() { multipass info "$1" --format json | python3 -c 'import json,sys; print(next(iter(json.load(sys.stdin)["info"].values()))["ipv4"][0])'; }
# multipass exec 1.17 on macOS spins forever if its stdout is /dev/null, so always give it a
# pipe (`| cat`; pipefail keeps the exit code). The alarm caps any other hang.
pipe() { local vm=$1; shift; perl -e 'alarm 300; exec @ARGV' multipass exec "$vm" -- "$@" | cat; }
on() { pipe "$@" </dev/null; }

REG=localhost:5050
# The registry listens on every interface so the VMs can reach it, and has no login: see
# the warning in docs/RUNNING.md.
if ! curl -fsS "$REG/v2/" >/dev/null 2>&1; then
  docker start swarm-registry >/dev/null 2>&1 ||
    docker run -d --name swarm-registry -p 5050:5000 registry:2 >/dev/null
  for _ in $(seq 30); do curl -fsS "$REG/v2/" >/dev/null 2>&1 && break; sleep 1; done
fi
for c in gateway worker producer; do
  curl -fsS "$REG/v2/as-$c/manifests/dev" -o /dev/null \
    -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.v2+json' 2>/dev/null && continue
  docker build -q -t "$REG/as-$c:dev" "$c" >/dev/null
  docker push -q "$REG/as-$c:dev" >/dev/null
  echo "pushed as-$c:dev"
done

for vm in "$SERVER" "${AGENTS[@]}"; do
  if multipass info "$vm" >/dev/null 2>&1; then multipass start "$vm"
  else multipass launch 24.04 --name "$vm" --cpus "$CPUS" --memory "$MEM" --disk "$DISK"; fi
done

# Manifests name swarm-registry:5000; on the VMs that resolves to the host's registry.
for vm in "$SERVER" "${AGENTS[@]}"; do
  host=$(on "$vm" sh -c "ip route show default | awk '{print \$3; exit}'")
  on "$vm" curl -fsS -m 10 "http://$host:5050/v2/" >/dev/null || {
    echo "$vm cannot reach the registry at $host:5050 (macOS firewall?)" >&2; exit 1; }
  printf 'mirrors:\n  "swarm-registry:5000":\n    endpoint: ["http://%s:5050"]\n' "$host" |
    pipe "$vm" sudo sh -c '
      f=/etc/rancher/k3s/registries.yaml; mkdir -p /etc/rancher/k3s; cat > $f.new
      if cmp -s $f.new $f; then rm $f.new; exit 0; fi
      mv $f.new $f
      # The installer does not restart k3s for this file, so do it here.
      for u in k3s k3s-agent; do
        if systemctl is-enabled -q $u 2>/dev/null; then systemctl restart $u; fi
      done'
done

install='curl -sfL https://get.k3s.io -o /tmp/k3s-install.sh && sh /tmp/k3s-install.sh'
on "$SERVER" sudo env INSTALL_K3S_VERSION="$K3S_VERSION" sh -c "$install server"
url="https://$(ip "$SERVER"):6443"
for vm in "${AGENTS[@]}"; do
  # Hand the join token over stdin, so it is never on a command line.
  on "$SERVER" sudo cat /var/lib/rancher/k3s/server/node-token |
    pipe "$vm" sudo sh -c 'umask 077; cat > /etc/rancher/k3s/join-token'
  on "$vm" sudo env INSTALL_K3S_VERSION="$K3S_VERSION" K3S_URL="$url" \
    K3S_TOKEN_FILE=/etc/rancher/k3s/join-token sh -c "$install agent"
done

(umask 077; on "$SERVER" sudo cat /etc/rancher/k3s/k3s.yaml |
  sed -e "s#https://127.0.0.1:6443#$url#" -e "s/: default\$/: $KUBE_CONTEXT/" > "$KUBECONFIG")
echo "waiting for 3 Ready nodes"
for _ in $(seq 90); do [ "$(kubectl get nodes --no-headers 2>/dev/null | grep -cw Ready)" = 3 ] && break; sleep 2; done
[ "$(kubectl get nodes --no-headers | grep -cw Ready)" = 3 ]

helm upgrade --install keda keda --repo https://kedacore.github.io/charts \
  -n keda --create-namespace --version 2.21.1 --wait --timeout 10m
kubectl apply -f deploy/crd.yaml -f deploy/core.yaml
kubectl -n swarm-system rollout status deploy/redis --timeout=300s
kubectl -n swarm-system rollout status deploy/gateway --timeout=300s
kubectl get nodes -o wide
