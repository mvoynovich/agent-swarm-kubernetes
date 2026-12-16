# Choose the k3d cluster in this terminal: `source infra/k3d/env.sh`. It has its own
# kubeconfig, so it never changes other terminals or ~/.kube/config.
if [ -n "${ZSH_VERSION:-}" ]; then eval '_self=${(%):-%x}'; else _self=${BASH_SOURCE[0]}; fi
_root=$(cd "$(dirname "$_self")/../.." && pwd)
if [ ! -s "$_root/infra/k3d/.kubeconfig" ] && [ -z "${CLUSTER_SETUP:-}" ]; then
  echo "no k3d cluster set up from $_root: run infra/k3d/up.sh first" >&2
  unset _self _root; return 1
fi
export KUBECONFIG="$_root/infra/k3d/.kubeconfig" KUBE_CONTEXT=k3d-swarm
export NODE_DRIVER=docker FAIL_NODE=k3d-swarm-agent-1
export RESULTS_DIR="$_root/experiments/results" FIGURES_DIR="$_root/experiments/figures"
export OPERATOR_REDIS_PORT=16379 OPERATOR_GATEWAY_PORT=18000 GW_PORT=18001
unset _self _root
echo "using k3d (k3d-swarm)"
