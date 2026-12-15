# Demo script (about 10 minutes)

A run-through to record. Each scene has what to **say**, what to **run** and what the viewer should **see**. Lines to type are in code blocks; the narration is under **Say**. Times are approximate.

## Before recording (not on camera)

Lay out three terminals side by side:

| Pane | Runs |
|---|---|
| **A** (large, left) | the commands below |
| **B** (top right) | `kubectl get agentswarms -A -w` |
| **C** (bottom right) | `kubectl -n team-a get pods -o wide -w` |

Plus a fourth terminal, off camera, running `operator/run.sh`.

```bash
kubectl config use-context k3d-swarm
kubectl get nodes                                   # 3 Ready
kubectl -n swarm-system get pods                    # redis + gateway Running
kubectl -n keda get pods                            # KEDA Running
kubectl get agentswarms -A                          # none left over (delete any)
kubectl -n swarm-system get secret live-llm         # exists, only if doing scene 6
kubectl -n swarm-system port-forward svc/gateway 18001:8000 >/dev/null 2>&1 &   # for curl
```

Make the font large. Open `experiments/figures/` in an image viewer for scene 7.

---

## Scene 1: The problem (≈1 min)

**Show:** the README's "Problems and Mechanisms" table, or the architecture diagram.

**Say:** "Agent swarms behave differently from web services. Agents spend most of their time waiting on an LLM, so they look idle to CPU-based autoscaling. They spend tokens, which Kubernetes knows nothing about. And a node failure can silently lose or duplicate in-flight work. We built a platform where a team submits a swarm as a Kubernetes resource. A custom operator, KEDA and an LLM gateway handle scaling, isolation, budgets and recovery."

## Scene 2: Submit a swarm, watch it scale from zero (≈1.5 min, the swarm itself takes ~1 min)

```bash
cat examples/research-a.yaml
kubectl apply -f examples/research-a.yaml
```

**See:**
- Pane B: `research-a` goes Pending → Running, Agents climbs 1 → 5 → 10, and it reaches 100/100 Succeeded in about 1 minute (dry run: 57 s, about 37k tokens).
- Pane C: worker pods appear, spread across both agent nodes, up to 10. They terminate once the queue is empty.

**Say:** "The operator registers a token budget with the gateway, seeds 100 tasks into a Redis stream and creates a KEDA ScaledObject. KEDA scales the workers on queue lag, not CPU, so it goes from zero to ten agents within seconds. When the work is done the swarm reports Succeeded and scales back to zero."

```bash
curl -s localhost:18001/admin/swarms/team-a/research-a | python3 -m json.tool
```

**Say:** "The gateway tracked every token: used, reserved, and overshoot, which is zero."

```bash
kubectl -n team-a delete agentswarm research-a
```

## Scene 3: Budget enforcement (≈1.5 min)

```bash
cat examples/demo-budget.yaml          # 200 tasks but only 12,000 tokens
kubectl apply -f examples/demo-budget.yaml
```

**See:** after about 30 s, pane B stops at roughly 30 of 200 with phase **BudgetExceeded** (dry run: 31/200, 11,459 of 12,000 tokens). Pane C shows the workers terminating.

```bash
kubectl -n team-a describe agentswarm tight-budget | sed -n '/Status:/,$p'
curl -s localhost:18001/admin/swarms/team-a/tight-budget | python3 -m json.tool
```

**Say:** "Before each call goes out, the gateway reserves that call's worst case against the budget in one atomic Redis step. When the budget can't cover the next call, the call is refused, and the operator stops the swarm. Overshoot is zero or negative: we never spend past the budget. Experiment 3 compares this to counting tokens after each call. With 32 concurrent agents, that overspent by about 57%."

```bash
kubectl -n team-a delete agentswarm tight-budget
```

## Scene 4: Isolation (≈1 min)

```bash
kubectl get ns team-a team-b -L swarms.csci6962.dev/tenant,pod-security.kubernetes.io/enforce
kubectl -n swarm-system get networkpolicy platform-ingress
# A pod outside a tenant namespace cannot reach Redis:
kubectl run probe -n default --restart=Never --image=redis:7.4.12-alpine -- \
  timeout 5 redis-cli -h redis.swarm-system ping
kubectl wait -n default pod/probe --for=jsonpath='{.status.phase}'=Failed --timeout=60s
kubectl logs -n default probe; kubectl delete pod -n default probe
```

**See:** `Could not connect to Redis at redis.swarm-system:6379: Connection refused`. Meanwhile, the workers in `team-a` reached Redis fine in scenes 2 and 3.

**Say:** "Each team gets its own namespace, which enforces the restricted pod security standard. A network policy lets only tenant worker pods reach Redis and the gateway. In Experiment 2, one team's runaway swarm pushed a small team's p95 latency to 77 seconds. With a pod quota and a per-team rate limit on the gateway, it dropped to 6 seconds."

## Scene 5: Node failure (≈4 min, optional; skip or speed up in editing)

```bash
kubectl apply -f examples/demo-failover.yaml        # 300 tasks, 6 agents
# wait until Done is ~60 in pane B, then:
docker stop k3d-swarm-agent-1
kubectl get nodes -w                                 # agent-1 goes NotReady after ~40 s (Ctrl-C)
```

**See:** in pane B, Done keeps rising and reaches 300/300 Succeeded about 4 minutes after the apply. `kubectl get nodes` still shows agent-1 NotReady.

```bash
kubectl -n swarm-system exec deploy/redis -- redis-cli HGET as:team-a:failover:meta dup_attempts
docker start k3d-swarm-agent-1
kubectl -n team-a delete agentswarm failover
```

**Say:** "We stopped a whole node mid-run. Workers acknowledge a task only after its result is stored, and results are keyed by task ID. Tasks that were in flight on the dead node sit unacknowledged until a surviving worker claims them with XAUTOCLAIM after 60 seconds. Every task finishes and none are duplicated. In Experiment 4 we lost no tasks and wrote no duplicate results."

`dup_attempts` prints an empty line (no duplicate was ever attempted). `HLEN as:team-a:failover:results` would print 300.

## Scene 6: A real model (≈1 min, needs the live-llm secret)

```bash
cat examples/demo-live.yaml          # llm: live, 10 tasks
kubectl apply -f examples/demo-live.yaml
# when Succeeded:
kubectl -n swarm-system exec deploy/redis -- redis-cli HGET as:team-a:live-demo:results t-000001
curl -s localhost:18001/admin/spend
kubectl -n team-a delete agentswarm live-demo
```

**Say:** "The same swarm can call a real model by changing one field. The gateway applies the same budgets, plus a platform-wide dollar cap. This run cost under half a cent. We checked our mock against grok-4.20 on 40 identical prompts. The mock is deliberately pessimistic: its latency tail is longer and it writes more tokens, so our results are a conservative case."

## Scene 7: Results (≈2 min)

Show each figure from `experiments/figures/`:

1. **`exp1_autoscaling.png`.** "CPU autoscaling never tracked the queue. The agents' CPU stayed under 20% while they waited on the LLM. The only scale-up, in one of three runs, came from a CPU spike as a worker started, and lasted 44 seconds. Median latency was about 4.5 minutes. KEDA reacted in about 4 seconds, for a 32-second median, at about twice the pod-minutes."
2. **`exp2_noisy_neighbor.png`.** "Quotas plus a per-team rate limit protect the small team. The rate limit is what matters most, because the shared resource is LLM throughput, not pods."
3. **`exp3_overshoot.png`.** "Post-call counting overshoots more as agents are added: 14% at 8 agents and 57% at 32. Reservation stays at or below the budget. The cost is that it stops a little early at high concurrency."
4. **`exp4_node_failure.png`.** "No tasks lost and no duplicates, and 3 in-flight tasks were reclaimed. Draining took 204 seconds, against 121 without a failure: the 60-second reclaim delay, plus fewer workers while the node was down."
5. **`live_validation.png`.** "The mock compared with grok-4.20 on 40 identical prompts: similar median latency, but the mock has a much longer tail and about 40% more tokens. So our experiments are a conservative case."

## Scene 8: Wrap-up (≈30 s)

**Say:** "Agent workloads need orchestration that understands queues, tokens and in-flight work. Queue-based autoscaling, gateway-side budget reservation, per-team rate limits and acknowledge-after-store processing cover each of those gaps. The code, manifests and data are in the repository, and docs/RUNNING.md reproduces everything."

---

## If something goes wrong on camera

| Symptom | Fix |
|---|---|
| A swarm stays `Pending` | Is the operator terminal running? Restart `operator/run.sh`. |
| New workers show `Running` but not `Ready` for a few seconds | This is normal. The network policy admits new pods after a short delay, and workers retry their first Redis connection for up to 30 s. If one ends up in `CrashLoopBackOff`, check `kubectl get ns team-a --show-labels` for the tenant label. |
| `kubectl apply` says the name exists | Delete the old swarm first. Its finalizer cleans up the Redis keys. |
| Live calls return `503 spend_cap_reached` | `curl -s -X DELETE localhost:18001/admin/spend` resets the platform counter. |
| agent-1 is still down after the failover scene | `docker start k3d-swarm-agent-1` |
