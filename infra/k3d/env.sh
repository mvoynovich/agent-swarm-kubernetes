# Choose the k3d cluster in this terminal: `source infra/k3d/env.sh` from the repo.
# k3d is also the default when nothing is sourced; use this to switch back from the VMs.
case "${KUBECONFIG:-}" in */infra/multipass/.kubeconfig) unset KUBECONFIG ;; esac
unset NODE_DRIVER FAIL_NODE RESULTS_DIR FIGURES_DIR OPERATOR_REDIS_PORT OPERATOR_GATEWAY_PORT
export KUBE_CONTEXT=k3d-swarm
kubectl config use-context k3d-swarm >/dev/null && echo "using k3d (k3d-swarm)"
