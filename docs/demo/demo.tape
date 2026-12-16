# Terminal recording of docs/DEMO.md scenes 2-6 against the k3d cluster.
# Needs: operator/run.sh running, the live-llm secret (scene 6), nothing else on the cluster.
# Run from the repo root:  vhs docs/demo/demo.tape   ->  docs/demo/demo.mp4
Output docs/demo/demo.mp4

Require kubectl
Require docker
Set Shell "bash"
Set FontSize 22
Set Width 1920
Set Height 1080
Set Padding 30
Set TypingSpeed 35ms
Set Theme "Github"
Set WaitTimeout 420s
Set WaitPattern /^\$ ?$/

Hide
Type "export PS1='$ ' PROMPT_COMMAND= BASH_SILENCE_DEPRECATION_WARNING=1" Enter
Type "source docs/demo/helpers.sh" Enter
Type "(kubectl -n swarm-system port-forward svc/gateway ${GW_PORT:-18001}:8000 >/dev/null 2>&1 &) ; sleep 2; clear" Enter
Sleep 3s
Show

# ---------------------------------------------------------------- title
Type "scene 'Agent swarms on Kubernetes' 'operator + KEDA + LLM gateway  ·  k3d: 1 server, 2 agent nodes'" Enter
Sleep 1s
Type "kubectl get nodes" Enter
Wait
Sleep 4s

# ---------------------------------------------------------------- scene 2
Type "scene 'Scene 2: submit a swarm, watch it scale from zero' 'KEDA scales workers on queue lag, not CPU'" Enter
Sleep 2s
Type "cat examples/research-a.yaml" Enter
Wait
Sleep 5s
Type "kubectl apply -f examples/research-a.yaml" Enter
Wait
Sleep 1s
Type "watch_swarm research-a" Enter
Wait
Sleep 4s
Type "budget research-a" Enter
Wait
Sleep 6s
Type "kubectl -n team-a delete agentswarm research-a" Enter
Wait
Sleep 1s

# ---------------------------------------------------------------- scene 3
Type "scene 'Scene 3: budget enforcement' '200 tasks, but only 12,000 tokens: the gateway reserves each call before it goes out'" Enter
Sleep 2s
Type "cat examples/demo-budget.yaml" Enter
Wait
Sleep 4s
Type "kubectl apply -f examples/demo-budget.yaml" Enter
Wait
Sleep 1s
Type "watch_swarm tight-budget" Enter
Wait
Sleep 4s
Type "kubectl -n team-a describe agentswarm tight-budget | sed -n '/Events:/,$p'" Enter
Wait
Sleep 3s
Type "budget tight-budget" Enter
Wait
Sleep 6s
Type "kubectl -n team-a delete agentswarm tight-budget" Enter
Wait
Sleep 1s

# ---------------------------------------------------------------- scene 4
Type "scene 'Scene 4: isolation' 'tenant namespaces: restricted pod security + a NetworkPolicy in front of Redis and the gateway'" Enter
Sleep 2s
Type "kubectl get ns team-a team-b -L swarms.csci6962.dev/tenant,pod-security.kubernetes.io/enforce" Enter
Wait
Sleep 3s
Type "kubectl -n swarm-system get networkpolicy" Enter
Wait
Sleep 3s
Type "# a pod outside a tenant namespace tries to reach Redis:" Enter
Type "kubectl run probe -n default --restart=Never --image=redis:7.4.12-alpine -- timeout 5 redis-cli -h redis.swarm-system ping" Enter
Wait
Type "kubectl wait -n default pod/probe --for=jsonpath='{.status.phase}'=Failed --timeout=60s && kubectl logs -n default probe" Enter
Wait
Sleep 5s
Type "kubectl delete pod -n default probe" Enter
Wait
Sleep 1s

# ---------------------------------------------------------------- scene 5
Type "scene 'Scene 5: node failure' '300 tasks on 6 agents; stop a whole node mid-run'" Enter
Sleep 2s
Type "kubectl apply -f examples/demo-failover.yaml" Enter
Wait
Type "watch_swarm failover 60" Enter
Wait
Sleep 2s
Type "docker stop k3d-swarm-agent-1" Enter
Wait
Sleep 1s
Type "watch_swarm failover 110" Enter
Wait
Sleep 2s
Hide
Type "watch_swarm failover 270" Enter
Wait
Show
Type "scene '... about 2 minutes later' 'surviving workers reclaimed in-flight tasks from the dead node with XAUTOCLAIM'" Enter
Sleep 3s
Type "watch_swarm failover" Enter
Wait
Sleep 3s
Type "kubectl get nodes" Enter
Wait
Sleep 3s
Type "rcli HLEN as:team-a:failover:results    # results stored" Enter
Wait
Type "rcli HGET as:team-a:failover:meta dup_attempts    # duplicate attempts (empty = none)" Enter
Wait
Sleep 5s
Type "docker start k3d-swarm-agent-1 && kubectl -n team-a delete agentswarm failover" Enter
Wait
Sleep 1s

# ---------------------------------------------------------------- scene 6
Type "scene 'Scene 6: a real model' 'same swarm, llm: live  ->  xAI grok-4.20 through the same gateway budgets + a $1 platform cap'" Enter
Sleep 2s
Type "cat examples/demo-live.yaml" Enter
Wait
Sleep 4s
Type "kubectl apply -f examples/demo-live.yaml" Enter
Wait
Type "watch_swarm live-demo" Enter
Wait
Sleep 3s
Type "result live-demo t-000001" Enter
Wait
Sleep 8s
Type "spend" Enter
Wait
Sleep 4s
Type "kubectl -n team-a delete agentswarm live-demo" Enter
Wait
Sleep 1s

Type "scene 'Done' 'results + figures: experiments/figures  ·  reproduce: docs/RUNNING.md'" Enter
Sleep 4s
