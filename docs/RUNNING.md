# Running and testing the platform

Everything here runs on one laptop. You need:

- Docker
- [k3d](https://k3d.io)
- kubectl
- helm
- [uv](https://docs.astral.sh/uv/)

The kubectl context is `k3d-swarm` throughout.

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

## 2. Cluster

```bash
# 1 server + 2 agents, with a local registry (push to localhost:5050)
k3d cluster create swarm --servers 1 --agents 2 \
  --registry-create swarm-registry:0.0.0.0:5050 --wait

# KEDA
helm repo add kedacore https://kedacore.github.io/charts && helm repo update
helm install keda kedacore/keda -n keda --create-namespace --version 2.21.1 --wait

# Build and push the images, then apply Redis + gateway + NetworkPolicy (swarm-system)
deploy/up.sh
kubectl apply -f deploy/crd.yaml
```

`deploy/up.sh` is safe to rerun after any code change: it rebuilds, pushes and restarts the gateway.

### Tenant namespaces

Workers can reach Redis and the gateway only from namespaces with the tenant label. The NetworkPolicy refuses traffic from other namespaces. Tenant pods must also meet the `restricted` Pod Security Standard:

```bash
kubectl create namespace team-a
kubectl label namespace team-a swarms.csci6962.dev/tenant=true \
  pod-security.kubernetes.io/enforce=restricted
```

The experiment harness labels `team-a` and `team-b` itself.

## 3. Run a swarm through the operator

The operator runs out-of-cluster. It port-forwards Redis to 16379 and the gateway to 18000, so leave this running in its own terminal:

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

Useful checks while it runs:

```bash
kubectl -n swarm-system port-forward svc/gateway 18001:8000 &
curl -s localhost:18001/admin/swarms/team-a/research-a   # budget: limit, used, reserved, overshoot
curl -s localhost:18001/admin/spend                      # live-provider spend vs platform cap
curl -s localhost:18001/metrics | grep ^as_              # Prometheus metrics
```

## 4. Live LLM (optional, costs money)

By default every swarm uses the free, seeded mock LLM. A swarm uses a real model only if its spec says `llm: live`. The gateway then calls one provider, which is set by `LIVE_PROVIDER` (`openai`, `xai` or `anthropic`).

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

See `experiments/run.py --help`. Results go to `experiments/results/<exp>/<config>/rep<N>/`, and `uv run plot.py` redraws every figure. Measured times on a laptop (2026-12-15):

| Command | What | Time |
|---|---|---|
| `uv run run.py exp3 --reps 3` | budget modes × {1, 8, 32} agents | ~27 min |
| `uv run run.py exp2 --reps 3` | noisy neighbor, none vs limits | ~20 min |
| `uv run run.py exp4 --reps 1` | stop a k3d agent node mid-run + baseline | ~6 min |
| `uv run run.py exp1 --reps 3` | CPU HPA vs KEDA under bursts | ~55 min |

Rules for running experiments:

- Run one experiment at a time, and don't run a swarm alongside them. The harnesses restart the gateway with their own settings and use team-a and team-b.
- Each harness resets the gateway's experiment knobs when it starts.
- `--skip-done` resumes an interrupted grid.

## 6. Local stack without Kubernetes

`docker compose` runs Redis, the gateway and 3 workers. See "Run locally" in the README.
