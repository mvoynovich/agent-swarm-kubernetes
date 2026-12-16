# Speaker notes

Narration for [`docs/demo/demo-full-vm.mp4`](demo/demo-full-vm.mp4) (8:59, no audio). Play the video and read each block when its time comes up. Every block fits its time at a normal speaking pace, with room to pause. The **bold cue** is what's on screen when you start.

To run the demo live instead, use [DEMO.md](DEMO.md).

| Time | Scene |
|---|---|
| 0:00 | 1. The problem |
| 0:36 | The cluster |
| 0:53 | 2. Scale from zero |
| 2:08 | 3. Budget enforcement |
| 3:11 | 4. Isolation |
| 3:43 | 5. Node failure |
| 5:56 | 6. A real model |
| 6:43 | 7. Results |
| 8:34 | 8. Wrap-up |

## 1. The problem

### 0:00–0:36
**Slide: "Agent swarms don't behave like web services"**

> Swarms of AI agents don't behave like web services. They spend most of their time waiting on a language model, so they look idle to CPU-based autoscaling. They spend tokens, which Kubernetes knows nothing about. One team's swarm can starve another's. And a node failure can lose or duplicate work in progress. We built a platform that handles all four. A team submits one resource, and our operator does the rest.

## The cluster

### 0:36–0:53
**Terminal: `multipass list`, then `kubectl get nodes`**

> This is a real Kubernetes cluster on three virtual machines: one server and two agent nodes. Each has its own kernel, so we can power one off later.

## 2. Scale from zero

### 0:53–1:05
**The `research-a` YAML file**

> Here's a swarm: one hundred tasks, up to ten agents, and a budget of fifty thousand tokens.

### 1:05–1:52
**Live view: agents go 1, 5, 10**

> The operator registers the budget with our gateway, puts a hundred tasks on a Redis queue, and creates an autoscaling rule. KEDA, the autoscaler, watches the length of the queue instead of CPU. *(pause until ten agents appear)* It goes from zero to ten agents in about half a minute, spread across both nodes.

### 1:52–2:08
**"Succeeded", then the budget output**

> All hundred tasks are done in fifty seconds. The gateway counted every token, and overshoot is zero.

## 3. Budget enforcement

### 2:08–2:47
**The `tight-budget` YAML file, then the live view**

> This swarm has two hundred tasks but only twelve thousand tokens, which isn't enough. Before each call goes out, the gateway reserves the most that call could cost, in one atomic step in Redis. If the budget can't cover it, the call is refused.

### 2:47–3:11
**"BudgetExceeded"**

> The operator stopped the swarm after thirty-one tasks. It used about eleven thousand three hundred of its twelve thousand tokens, and overshoot is zero. We never spend past the budget.

## 4. Isolation

### 3:11–3:43
**Namespaces, network policy, then "Connection refused"**

> Each team gets its own namespace with strict pod security. A network policy lets only team workers and the platform's own components reach Redis. Here, a pod outside a team namespace tries to connect. *(wait for the error)* Connection refused.

## 5. Node failure

### 3:43–4:35
**Live view: `failover` starts**

> Now the hard one: three hundred tasks on six agents, three on each node. *(pause while it scales up)* A worker acknowledges a task only after its result is safely stored. So if a worker dies, its task is still on the queue, marked as unfinished. Once about sixty tasks are done, we'll power off one of the virtual machines.

### 4:35–4:57
**`multipass stop --force swarm-agent-1`**

> That's the equivalent of pulling the plug. The pods on that machine still say Running, but they're gone. Kubernetes is showing the last status it received.

### 4:57–5:17
**"... about 2 minutes later"**

> We've skipped ahead two minutes. The surviving workers claimed the dead machine's unfinished tasks after sixty seconds, and kept going.

### 5:17–5:56
**"Succeeded", then `kubectl get nodes`**

> All three hundred tasks finished, even though the node is still down: it shows NotReady. There are three hundred stored results, and the duplicate counter is empty. Nothing was lost, and no result was stored twice. Then we turn the machine back on.

## 6. A real model

### 5:56–6:43
**The `live-demo` YAML file, then the live view**

> Everything so far used a simulated model, which makes the experiments free and repeatable. Changing one field sends the same kind of swarm to a real one, xAI's Grok. This clip was recorded on our container-based cluster, with the same gateway and worker code. *(pause until it succeeds)* Ten tasks finish in about twenty seconds, for under half a cent. Here's one of the answers, and the total spend against a one-dollar cap.

## 7. Results

### 6:43–7:13
**Slide: "CPU autoscaling never tracked the queue"**

> First, autoscaling. We sent three bursts of tasks. The orange line is CPU-based scaling: it never added an agent, because CPU stayed under thirty percent. Tasks took about five minutes at the median. Blue is our queue-based scaling, at thirty-two seconds. The trade-off is about twice the pod time.

### 7:13–7:30
**Slide: "Rate limits protect the small team"**

> Second, a noisy neighbor. With no limits, ninety-five percent of the small team's tasks finished within sixty seconds. With a pod quota and a rate limit, that dropped to six.

### 7:30–7:50
**Slide: "Reserving tokens up front stops overspending"**

> Third, budgets. Counting tokens after each call overspent by fifty-five percent with thirty-two agents. Reserving first never overspent, though it stops about fourteen percent early.

### 7:50–8:16
**Slide: "Powering off a VM loses no work"**

> Fourth, node failure. We stopped or powered off a virtual machine six times. No task was lost, and no result was duplicated. The work took about eighty seconds longer, mostly because half the agents were gone. Our container-based cluster gave similar times.

### 8:16–8:34
**Slide: "The mock LLM is a conservative stand-in"**

> Finally, we compared our simulated model with Grok. The simulation has slower worst cases and writes about forty percent more tokens, so it's a conservative test.

## 8. Wrap-up

### 8:34–8:59
**Slide: "Orchestrate on queues, tokens and in-flight work"**

> Agents need orchestration that understands queues, tokens and unfinished work. Scale on the queue, reserve tokens before spending them, limit each team, and acknowledge work only once it's stored. The code, the data and the steps to reproduce it are all in our repository. Thank you.

## Questions you might get

- **Why does the mock LLM matter?** It is seeded, so runs are free and repeatable. We checked it against a real model on 40 identical prompts.
- **Why does reservation leave budget unspent?** It reserves the longest possible answer for every call in flight. With more agents, more is held back at once.
- **What if a worker stores a result but dies before acknowledging it?** Another worker redoes the task, but results are keyed by task ID and only the first is kept. So the tokens can be spent twice, but there is never a second result.
- **Are the three VMs separate machines?** No, they share one laptop. Each has its own kernel, so the failure is real, but absolute times would differ on separate servers.
- **Is it production-ready?** No. The gateway's admin API and Redis have no login yet, and each runs as a single copy on the server node.
- **What did you leave out of the proposal?** Gang admission, turning task reclaim off, and different eviction timings. [RESULTS.md](RESULTS.md#limits) has the full list.
