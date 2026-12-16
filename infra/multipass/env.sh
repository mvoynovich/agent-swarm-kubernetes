# Choose the Multipass VM cluster in this terminal: `source infra/multipass/env.sh` from the
# repo. kubectl, the operator, the harness, the plots and the demo recorder then use the VMs.
# Go back with `source infra/k3d/env.sh`.
_root=$(git rev-parse --show-toplevel)
export KUBECONFIG="$_root/infra/multipass/.kubeconfig"
export KUBE_CONTEXT=swarm-vm
export NODE_DRIVER=multipass
export FAIL_NODE=swarm-agent-1
export RESULTS_DIR="$_root/experiments/results-vm"     # never the k3d results/
export FIGURES_DIR="$_root/experiments/figures-vm"
export OPERATOR_REDIS_PORT=26379 OPERATOR_GATEWAY_PORT=28000   # can run beside the k3d operator
unset _root
echo "using the Multipass VMs (swarm-vm)"
