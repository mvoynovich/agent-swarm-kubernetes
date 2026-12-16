#!/usr/bin/env bash
# Record the terminal scenes: docs/demo/record.sh [2-5|6]   -> docs/demo/{k3d,vm}-scenes-<part>.mp4
# Records the cluster this terminal has selected (source infra/k3d/env.sh or infra/multipass/env.sh).
# Needs operator/run.sh running against the same cluster and nothing else on it.
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${KUBE_CONTEXT:?select a cluster first: source infra/k3d/env.sh or infra/multipass/env.sh}"
part=${1:-2-5}; name=k3d; [ "${NODE_DRIVER:-docker}" = multipass ] && name=vm
dir=$(mktemp -d); tape=$dir/demo.tape; trap 'rm -rf "$dir"' EXIT
python3 - "$part" "$name" > "$tape" <<'PY'
import sys
part, name = sys.argv[1:]
s = open("docs/demo/demo.tape").read()
head, rest = s.split("# ---------------------------------------------------------------- title")
body, live = rest.split("# ---------------------------------------------------------------- scene 6")
live = live.split("Type \"scene 'Done'")[0]
s = head + (body if part == "2-5" else live)
s = s.replace("Output docs/demo/demo.mp4", f"Output docs/demo/{name}-scenes-{part}.mp4")
if name == "vm":
    for a, b in (
        ("k3d: 1 server, 2 agent nodes", "3 Multipass VMs: 1 server, 2 agents"),
        ('Type "kubectl get nodes" Enter\nWait\nSleep 4s',
         'Type "multipass list" Enter\nWait\nSleep 3s\nType "kubectl get nodes" Enter\nWait\nSleep 4s'),
        ("stop a whole node mid-run", "power off a whole VM mid-run"),
        ("docker stop k3d-swarm-agent-1", "multipass stop --force swarm-agent-1"),
        ("docker start k3d-swarm-agent-1", "multipass start swarm-agent-1"),
    ):
        assert part == "6" or a in s, a
        s = s.replace(a, b)
print(s)
PY
vhs "$tape"
