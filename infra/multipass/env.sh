# Choose the Multipass VM cluster in this terminal: `source infra/multipass/env.sh`.
# kubectl, the operator, the harness, the plots and the demo recorder then use the VMs.
# Go back with `source infra/k3d/env.sh`.
if [ -n "${ZSH_VERSION:-}" ]; then eval '_self=${(%):-%x}'; else _self=${BASH_SOURCE[0]}; fi
_root=$(cd "$(dirname "$_self")/../.." && pwd)
if [ ! -s "$_root/infra/multipass/.kubeconfig" ] && [ -z "${CLUSTER_SETUP:-}" ]; then
  echo "no VM cluster set up from $_root: run infra/multipass/up.sh first" >&2
  unset _self _root; return 1
fi
export KUBECONFIG="$_root/infra/multipass/.kubeconfig" KUBE_CONTEXT=swarm-vm
export NODE_DRIVER=multipass FAIL_NODE=swarm-agent-1
export RESULTS_DIR="$_root/experiments/results-vm"     # never the k3d results/
export FIGURES_DIR="$_root/experiments/figures-vm"
export OPERATOR_REDIS_PORT=26379 OPERATOR_GATEWAY_PORT=28000 GW_PORT=28001   # beside k3d's
unset _self _root
echo "using the Multipass VMs (swarm-vm)"
