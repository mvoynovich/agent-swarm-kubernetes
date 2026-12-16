# Running and testing the platform

Everything runs on one laptop. The cluster can be either **k3d** (Kubernetes nodes as Docker containers) or **three Multipass VMs**. The operator, manifests, images and experiment commands are the same on both.

## Choose a cluster

| | k3d | Multipass VMs |
|---|---|---|
| A node is | a Docker container | an Ubuntu 24.04 VM with its own kernel |
| Use it for | development, quick demos | final results, real node failure |
| Memory | shares Docker's VM | 6 GB (3 × 2 GB) on top of Docker |
| **Create or start** | `infra/k3d/up.sh` | `infra/multipass/up.sh` |
| **Select in a terminal** | `source infra/k3d/env.sh` | `source infra/multipass/env.sh` |
| **Check it works** | `infra/smoke.sh` | `infra/smoke.sh` |
| Stop, keeping everything | `k3d cluster stop swarm` | `multipass stop swarm-server swarm-agent-0 swarm-agent-1` |
| kubectl context | `k3d-swarm` | `swarm-vm` |
| Fail a node | `docker stop k3d-swarm-agent-1` | `multipass stop --force swarm-agent-1` |
| Bring it back | `docker start k3d-swarm-agent-1` | `multipass start swarm-agent-1` |
| Results and figures | `experiments/results/`, `experiments/figures/` | `experiments/results-vm/`, `experiments/figures-vm/` |

**The choice belongs to the terminal, not the machine.** Source the `env.sh` in every terminal you open: the one for the operator, the one for `kubectl`, the one for experiments. Each cluster has its own kubeconfig, so selecting one never changes another terminal or your `~/.kube/config`. To see what a terminal is using, run `kubectl get nodes`.

Quick start, k3d:

```bash
infra/k3d/up.sh                    # create or start the cluster, KEDA, images, platform
source infra/k3d/env.sh
infra/smoke.sh                     # 20-task swarm; ends with "SMOKE OK"
```

Quick start, VMs:

```bash
brew install --cask multipass      # once; asks for your password
infra/multipass/up.sh              # about 2 min, plus the first image download
source infra/multipass/env.sh
infra/smoke.sh
```

Both can run at once, but on a 16 GB machine that causes heavy swapping. Stop one before running experiments or recording. They share one image registry (the `swarm-registry` container on port 5050), so a build pushed for one is what the other pulls.

> **Security:** the registry has no login and listens on every network interface, because the VMs have to reach it. Anyone who can reach port 5050 on this machine could replace an image, and a replaced gateway image could read the live API key. Don't run it on a shared or public network, or block port 5050 in the firewall. Stop it when you're done: `docker stop swarm-registry`.

You need Docker, kubectl, helm and [uv](https://docs.astral.sh/uv/), plus [k3d](https://k3d.io) or [Multipass](https://multipass.run).

## 1. Unit tests (no cluster)

Each component is a uv project. The gateway, worker and producer tests need a Redis 7 on port 6390:

```bash
docker run -d --rm --name as-test-redis -p 6390:6379 redis:7.4-alpine
(cd gateway && uv run pytest -q)
(cd worker && uv run pytest -q)
(cd producer && uv run pytest -q)
(cd operator && uv run pytest -q)
docker stop as-test-redis
```

## 2. Cluster details

Both `up.sh` scripts are safe to rerun, and both install the same things: k3s v1.36 with one server and two agents, KEDA 2.21.1, Redis, the gateway and the AgentSwarm CRD.

After a code change, rebuild and redeploy to the selected cluster:

```bash
deploy/up.sh                       # builds, pushes, restarts the gateway
```

### k3d by hand

`infra/k3d/up.sh` does the equivalent of:

```bash
k3d cluster create swarm --servers 1 --agents 2 \
  --registry-create swarm-registry:0.0.0.0:5050 --kubeconfig-update-default=false --wait
k3d kubeconfig get swarm > infra/k3d/.kubeconfig && chmod 600 infra/k3d/.kubeconfig
source infra/k3d/env.sh
helm upgrade --install keda keda --repo https://kedacore.github.io/charts \
  -n keda --create-namespace --version 2.21.1 --wait
deploy/up.sh
kubectl apply -f deploy/crd.yaml
```

### What the VM script does

1. Starts the image registry on port 5050 if it isn't running, and builds any missing image. k3d is not needed.
2. Launches `swarm-server`, `swarm-agent-0` and `swarm-agent-1` (2 CPUs, 2 GB, 10 GB disk each; override with `CPUS`, `MEM`, `DISK`).
3. Points each VM's `swarm-registry:5000` at the registry on the host.
4. Installs k3s, joins the agents, and writes `infra/multipass/.kubeconfig` (not in git).
5. Installs KEDA and the platform.

To delete the VMs for good: `multipass delete --purge swarm-server swarm-agent-0 swarm-agent-1`.

### If something goes wrong

| Symptom | Fix |
|---|---|
| `kubectl` shows the wrong nodes | This terminal has the other cluster selected. Source the `env.sh` you want. |
| `cannot reach the registry` from a VM | Allow Multipass through the macOS firewall and in Privacy & Security → Local Network. |
| `multipass exec` hangs at 100% CPU | Multipass 1.17 on macOS does this when its output is `/dev/null`. Pipe it instead (`\| cat`). |
| A swarm stays `Pending` | The operator isn't running, or is running against the other cluster. |
| k3d pods fail just after a restart | The nodes look Ready before they have rejoined. `infra/k3d/up.sh` waits for this. |
| `up.sh` for k3d says a registry already exists | The VM script created it first. Follow the message: remove that container and rerun. |

### Tenant namespaces

Workers can reach Redis and the gateway only from namespaces with the tenant label. The NetworkPolicy refuses traffic from other namespaces. Tenant pods must also meet the `restricted` Pod Security Standard:

```bash
kubectl create namespace team-a
kubectl label namespace team-a swarms.csci6962.dev/tenant=true \
  pod-security.kubernetes.io/enforce=restricted
```

The experiment harness labels `team-a` and `team-b` itself.

## 3. Run a swarm through the operator

The operator runs out-of-cluster, against the cluster its terminal has selected. Leave it running in its own terminal. It port-forwards Redis and the gateway (to 16379 and 18000 for k3d, 26379 and 28000 for the VMs), and refuses to start if one is already running:

```bash
operator/run.sh
```

Then, in another terminal:

```bash
kubectl apply -f examples/research-a.yaml      # 100 tasks, up to 10 agents, mock LLM
kubectl get agentswarms -A -w                   # Phase / Done / Total / Tokens / Agents
kubectl -n team-a get pods -w                   # KEDA scales the workers 0 -> 10 -> 0
kubectl -n team-a delete agentswarm research-a  # the finalizer removes pods, budget and Redis keys
```

Useful checks while it runs. `env.sh` sets `GW_PORT`, which differs per cluster:

```bash
kubectl -n swarm-system port-forward svc/gateway $GW_PORT:8000 &
curl -s localhost:$GW_PORT/admin/swarms/team-a/research-a   # budget: limit, used, reserved, overshoot
curl -s localhost:$GW_PORT/admin/spend                      # live-provider spend vs platform cap
curl -s localhost:$GW_PORT/metrics | grep ^as_              # Prometheus metrics
```

## 4. Live LLM (optional, costs money)

By default every swarm uses the free, seeded mock LLM. A swarm uses a real model only if its spec says `llm: live`. The key is stored per cluster, so add it to each one you want to use. The gateway then calls one provider, which is set by `LIVE_PROVIDER` (`openai`, `xai` or `anthropic`).

### Put the API key in a Secret

Do this in your own terminal. The key never appears on screen, in shell history or on any command line (`ps` can't see it):

```bash
read -rs "LIVE_KEY?API key: "          # zsh;  bash: read -rsp 'API key: ' LIVE_KEY; echo
printf %s "$LIVE_KEY" | kubectl -n swarm-system create secret generic live-llm \
  --from-file=LIVE_API_KEY=/dev/stdin
unset LIVE_KEY

kubectl -n swarm-system set env deploy/gateway LIVE_PROVIDER=xai SPEND_CAP_USD=1
```

The gateway reads the key only at startup. The `set env` restarts it; if nothing changed, run `kubectl -n swarm-system rollout restart deploy/gateway` instead. `LIVE_MODEL` overrides the provider's default model. The defaults are `gpt-6-luna`, `grok-4.20-0309-non-reasoning` and `claude-haiku-5-5`.

### Spending guards

- **Provider limit (the only hard ceiling):** set a spend limit in the provider's console before anything else.
- **Platform cap:** `SPEND_CAP_USD` (default 5) is enforced by the gateway. Each live call reserves its worst-case cost against it before going out, and calls at the cap get `503 spend_cap_reached`. It protects against bugs and runaway swarms, **not against a tenant**:
  - the gateway's `/admin/*` routes and Redis have no authentication yet;
  - tenant worker pods can reach both, so a tenant could reset the counter or raise its own budget.

  See #56.
- **Per-swarm budget:** `tokenBudget` caps each swarm on its own, with the same caveat.

### Run the validation

Run nothing else on the cluster at the same time, or the latency numbers include contention. Part b needs `operator/run.sh` running in another terminal.

```bash
cd experiments
uv run run.py live          # or: live a / live b. Each part replaces only its own entry in results.json
uv run plot.py live         # figures/live_validation.png + a table
```

Part a sends the same 40 prompts through the gateway, once to the mock and once to the live model, and records latency and tokens per call. Part b runs a 20-task, 4-agent AgentSwarm with `llm: live` through the operator and KEDA. The whole run costs about $0.03 on grok-4.20.

### Clean up afterwards

```bash
kubectl -n swarm-system delete secret live-llm
kubectl -n swarm-system set env deploy/gateway LIVE_PROVIDER- SPEND_CAP_USD-   # back to core.yaml
kubectl -n swarm-system rollout restart deploy/gateway   # drop the key from memory even if set env changed nothing
```

`deploy/up.sh` would not remove these env vars: `kubectl apply` keeps fields it never set. When you're done with live runs, also revoke or rotate the key in the provider's console.

## 5. Experiments (mock LLM)

```bash
source infra/multipass/env.sh      # or infra/k3d/env.sh
cd experiments
uv run run.py exp4 --reps 3
uv run plot.py exp4
uv run plot_vm.py                  # Experiment 4 on both clusters, side by side
```

See `experiments/run.py --help`. Each run goes to `<exp>/<config>/rep<N>/` under the selected cluster's results directory, and `uv run plot.py` redraws its figures. The findings are in [RESULTS.md](RESULTS.md). Measured times on a laptop (2026-12-15):

| Command | What | Time |
|---|---|---|
| `uv run run.py exp3 --reps 3` | budget modes × {1, 8, 32} agents | ~27 min |
| `uv run run.py exp2 --reps 3` | noisy neighbor, none vs limits | ~20 min |
| `uv run run.py exp4 --reps 1` | stop an agent node mid-run + baseline; on the VMs also a forced power-off | ~6 min (VMs: ~11 min) |
| `uv run run.py exp1 --reps 3` | CPU HPA vs KEDA under bursts | ~55 min |

Rules for running experiments:

- Run one experiment at a time, and don't run a swarm alongside them. The harnesses restart the gateway with their own settings and use team-a and team-b.
- Each harness resets the gateway's experiment knobs when it starts.
- `--skip-done` resumes an interrupted grid.

## 6. Local stack without Kubernetes

`docker compose` runs Redis, the gateway and 3 workers. See "Run locally" in the README.
