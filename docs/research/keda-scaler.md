# KEDA `redis-streams` scaler and CPU HPA baseline (Experiment 1)

Researched 2026-12-14 for GitHub issue #40. Sources were read on that date. Versions: KEDA v2.21.1, KEDA chart 2.21.1, k3s stable v1.37.3+k3s1, k3d v5.9.0.

## Question

How should the KEDA `redis-streams` scaler be configured to scale the worker Deployment from 0 to `maxAgents` on queue depth? What does the CPU-based HPA baseline need? Setup: k3d with 1 server and 2 agents, a 10 CPU / 8 GB Docker host, the k3d registry, and a Redis Stream consumed by a consumer group.

## Short answer

- **Which metric.** One `redis-streams` trigger measures exactly one of three things:
  - `lagCount`: entries not yet delivered to the group.
  - `pendingEntriesCount`: entries delivered but not yet ACKed (the PEL).
  - `streamLength`: `XLEN`.

  "Tasks waiting + in flight" is **lag + pending**, so no single trigger measures it. Define two triggers on the same `consumerGroup`, one in lag mode and one in pending mode, and add them with `advanced.scalingModifiers.formula`.
- **Requirements.** Lag mode needs Redis 7+. It is also the only mode that can activate from zero replicas. With no consumers running, the PEL never grows.
- **Scale to zero.** Use `minReplicaCount: 0` and a short `cooldownPeriod`. KEDA's operator handles 0↔1, using `pollingInterval` and the activation thresholds. The HPA that KEDA generates handles 1↔N: it queries the KEDA metrics server every `--horizontal-pod-autoscaler-sync-period` (default 15 s). Scale-down speed for 1↔N is governed by `advanced.horizontalPodAutoscalerConfig.behavior.scaleDown.stabilizationWindowSeconds`, which defaults to 300 s. Shorten it (for example to 30 s) for ~5-minute runs.
- **Versions.** Pin the cluster to **Kubernetes 1.36**, for example `--image rancher/k3s:v1.36.7-k3s1`. KEDA v2.21 supports K8s 1.34–1.36, but the current k3s stable channel is **1.37.3**, which is outside KEDA's tested matrix.
- **CPU baseline.** k3s ships metrics-server as a packaged add-on. A plain `autoscaling/v2` HPA needs CPU `requests` on the worker container and `averageUtilization`, and it cannot go below 1 replica. Never let the ScaledObject and the baseline HPA target the Deployment at the same time.

## Findings

### 1. Trigger metadata: `pendingEntriesCount` vs `streamLength` vs `lagCount`

**What each mode measures**

| Mode | Redis command | Measures | Needs `consumerGroup` | Default target |
|---|---|---|---|---|
| `pendingEntriesCount` | `XPENDING stream group` | Size of the group's Pending Entries List: delivered to a consumer but not ACKed, i.e. **in flight** | yes | 5 |
| `streamLength` | `XLEN stream` | Total entries in the stream, including already-processed ones unless they are XDEL'd or trimmed | no; used when `consumerGroup` is absent | 5 |
| `lagCount` | `XINFO GROUPS stream` → `lag` | Entries not yet delivered to the group, i.e. **waiting** | yes | none; setting it non-zero selects lag mode |

Sources: [KEDA redis-streams docs](https://keda.sh/docs/latest/scalers/redis-streams/), [scaler source v2.21.1](https://github.com/kedacore/keda/blob/v2.21.1/pkg/scalers/redis_streams_scaler.go). Redis defines `pending` as "messages that were delivered but are yet to be acknowledged" and `lag` as "the number of entries in the stream that are still waiting to be delivered to the group's consumers, or a NULL when that number can't be determined" ([Redis XINFO GROUPS](https://redis.io/docs/latest/commands/xinfo-groups/)).

**Precedence.** In `Validate()` ([source](https://github.com/kedacore/keda/blob/v2.21.1/pkg/scalers/redis_streams_scaler.go)):
- If `consumerGroup` is set and `lagCount != 0`, the trigger runs in **lag** mode and `pendingEntriesCount` is zeroed.
- If `consumerGroup` is set and `lagCount` is unset or 0, it runs in **pending** mode.
- If there is no `consumerGroup`, it runs in **streamLength** mode, and `lagCount` and `pendingEntriesCount` are ignored.

So `lagCount` takes precedence over `pendingEntriesCount`, and `consumerGroup` decides between group modes and `XLEN`. The docs only say that `consumerGroup` switches between `pendingEntriesCount` and `streamLength`. The lag-over-pending precedence is visible only in the source.

**Redis version.**
- Streams need Redis 5.0+. Lag mode needs **Redis 7+**: "Redis 7+ is required for this feature to run" ([docs](https://keda.sh/docs/latest/scalers/redis-streams/)).
- The scaler enforces this. It parses `redis_version` from `INFO` and returns the error `"redis version 7+ required for lag"` when the major version is below 7. There is no fallback ([source](https://github.com/kedacore/keda/blob/v2.21.1/pkg/scalers/redis_streams_scaler.go)).

**Activation.**
- There is a single activation parameter, `activationLagCount`, with default `0`.
- The source applies it in **every** mode: `GetMetricsAndActivity` returns `metricCount > ActivationLagCount` ([source](https://github.com/kedacore/keda/blob/v2.21.1/pkg/scalers/redis_streams_scaler.go)). The docs describe it only for lag mode.
- There is no `activationPendingEntriesCount` or `activationStreamLength`.

**Why lag is the only mode that can scale from zero.** The docs call lag "the only mode that can scale to zero" ([docs](https://keda.sh/docs/latest/scalers/redis-streams/)). The mechanism follows from Redis semantics:
- At 0 replicas nobody calls `XREADGROUP`, so the PEL stays 0 and new tasks never activate a pending-mode trigger.
- `XLEN` does not drop on `XACK`, so a `streamLength` trigger never returns to 0 unless the stream is trimmed.

**Edge cases in lag mode** ([source](https://github.com/kedacore/keda/blob/v2.21.1/pkg/scalers/redis_streams_scaler.go)):
- If the stream key does not exist, the scaler returns lag 0.
- If the stream exists but the consumer group is not registered yet, it falls back to `XLEN`. This is good for a cold start before any worker has created the group.
- If Redis returns `lag = NULL`, KEDA's go-redis v9.23.0 parses it as **-1** ([go-redis command.go](https://github.com/redis/go-redis/blob/v9.23.0/command.go)). The metric is then inactive, and the swarm would scale toward 0 while work exists. Redis returns NULL in two cases ([Redis XINFO GROUPS](https://redis.io/docs/latest/commands/xinfo-groups/)):
  - The group was created or `SETID` with an arbitrary ID, meaning anything other than the first entry, the last entry, or `0-0`.
  - Entries between `last-delivered-id` and the stream end were XDEL'd or trimmed.

  **The workers must therefore not `XDEL` or `MAXLEN`-trim undelivered entries, and the group must be created at `0` or `$`.**

**Which metric fits "tasks waiting + in flight".**
- Neither single mode fits. Lag counts waiting tasks only. Pending counts in-flight tasks only.
- With lag alone, the scaler goes inactive once the last task is *delivered*, even while agents are still working on it. After `cooldownPeriod`, KEDA scales to 0 and kills in-flight tasks. That matters with a short cooldown and multi-minute agent tasks.
- Use two named triggers and combine them with `advanced.scalingModifiers`. That creates one composite metric from an `expr` formula that references triggers by `name`. It has `target`, `activationTarget` (default 0), and `metricType` (default `AverageValue`) ([ScaledObject spec, scalingModifiers](https://keda.sh/docs/latest/reference/scaledobject-spec/#scalingmodifiers)).
- With `AverageValue`, the HPA computes `desired = ceil(metric / target)`. Example: "a queue of 20 messages with a threshold of 5 gives 20 / 5 = 4 replicas" ([spec](https://keda.sh/docs/latest/reference/scaledobject-spec/)). With `target: "1"`, the swarm gets one agent per waiting or in-flight task, capped at `maxReplicaCount`.

### 2. Scale-to-zero, cooldown, activation vs scaling, HPA behavior

All of the following comes from the [ScaledObject spec](https://keda.sh/docs/latest/reference/scaledobject-spec/) unless noted.

- **`minReplicaCount`** defaults to **0**, so scale-to-zero is the default. **`maxReplicaCount`** defaults to 100 and is passed to the HPA as `maxReplicas`.
- **`cooldownPeriod`** defaults to **300 s**. It is the wait after the last active trigger before scaling to 0, and it **only applies to scaling to 0**. 1↔N is handled by the HPA.
- **`initialCooldownPeriod`** defaults to 0. It delays the cooldown after the ScaledObject is created.
- **`idleReplicaCount`** must be below `minReplicaCount`, and "the only supported value for this property is 0". It is only useful if you want, say, `min=1` while active but 0 while idle. It is not needed here.
- **Activation vs scaling** ([scaling-deployments](https://keda.sh/docs/latest/concepts/scaling-deployments/)):
  - The *activation* phase (0↔1) is decided by the KEDA operator from the scaler's `IsActive` result, which compares against the activation threshold.
  - The *scaling* phase (1↔N) is decided by "the HPA controller", using the metric value against the target.
  - Activation takes priority when the two disagree.
  - "If the minimum replicas is >= 1, the scaler is always active and the activation value will be ignored."
- **`advanced.horizontalPodAutoscalerConfig.behavior`** is passed straight into the generated HPA, named `keda-hpa-<scaledobject-name>` ([spec](https://keda.sh/docs/latest/reference/scaledobject-spec/)).
- **Kubernetes default HPA behavior** ([K8s HPA docs](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/)):
  - scaleDown: `stabilizationWindowSeconds: 300`, plus one policy of 100% per 15 s.
  - scaleUp: `stabilizationWindowSeconds: 0`, plus two policies (100% or 4 pods per 15 s) with `selectPolicy: Max`.
  - The 300 s comes from `--horizontal-pod-autoscaler-downscale-stabilization`, which "defaults to 5 minutes".
  - Only the fields you set are overridden; the rest "are merged with default values".
- **For ~5-minute runs:**
  - Set `scaleDown.stabilizationWindowSeconds` to about 30 s. Otherwise the 1↔N scale-down shows nothing within a run.
  - Set `cooldownPeriod` to about 30–60 s so N→0 is observable.
  - Use the same `behavior` block in the CPU HPA, for fairness.
- **`tolerance`** in `behavior` requires K8s ≥1.34, where it is beta ([spec](https://keda.sh/docs/latest/reference/scaledobject-spec/)). The cluster-wide default is 10% ([K8s HPA docs](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/)). Leave it at the default.

### 3. `pollingInterval` vs HPA sync period, and metric caching

- **`pollingInterval`** defaults to **30 s** and sets how often KEDA checks each trigger. "While replicas are at 0, KEDA alone polls at this rate" ([spec](https://keda.sh/docs/latest/reference/scaledobject-spec/)). It therefore bounds the 0→1 reaction time: worst case is about `pollingInterval` plus pod startup time.
- **For 1↔N**, "Kubernetes (HPA controller) asks for a metric every few seconds (as defined by `--horizontal-pod-autoscaler-sync-period`, usually 15s)". Those requests go to the KEDA metrics server, which queries the scaler ([scaling-deployments](https://keda.sh/docs/latest/concepts/scaling-deployments/)). The K8s docs confirm the 15 s default ([K8s HPA docs](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/)).
- **New in v2.21.** If `minReplicaCount > 0` and none of `idleReplicaCount`, `useCachedMetrics` or `scalingModifiers` is used, KEDA stops polling triggers and reuses the HPA's metric values. `pollingInterval` then only refreshes status and events ([spec](https://keda.sh/docs/latest/reference/scaledobject-spec/); v2.21.0 release highlight "Reduce redundant scaler-backend requests when the HPA already owns the scaling decision", [releases](https://github.com/kedacore/keda/releases)). This does not apply to our config, because `minReplicaCount: 0` and `scalingModifiers` are used.
- **`useCachedMetrics`** is a per-trigger field, default `false`. The metrics server "tries to read metric from the cache first", and the cache is refreshed every `pollingInterval` ([scaling-deployments](https://keda.sh/docs/latest/concepts/scaling-deployments/); [spec](https://keda.sh/docs/latest/reference/scaledobject-spec/)).
  - It reduces load on Redis.
  - The cost is that HPA decisions use values up to `pollingInterval` old.
  - It is not supported for `cpu`, `memory` or `cron` triggers.
  - Redis `XPENDING` and `XINFO GROUPS` are cheap (XINFO GROUPS is O(1), per [Redis](https://redis.io/docs/latest/commands/xinfo-groups/)), so leave caching **off** for the experiment, which gives the freshest metric at each HPA sync.
- **Implication for the comparison.**
  - KEDA's 1↔N reaction time is set by the HPA sync period, exactly like the CPU HPA's. Only 0→1 depends on `pollingInterval`.
  - With `pollingInterval: 5`, 0→1 takes about 5 s plus pod start.
  - The sync period is a kube-controller-manager flag. On k3s it can be changed with `--kube-controller-manager-arg` ([k3s server CLI](https://docs.k3s.io/cli/server)), but it is cluster-wide and affects both arms equally. Keep the 15 s default unless there is a reason to change it.
- **External metrics replica count.** For external metrics, "the replica count is based on the number of Running and Ready Pods" ([K8s HPA docs](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/)).

### 4. Versions and compatibility

- **KEDA.** The latest release is **v2.21.1** (2026-11-15). The chart `kedacore/keda` **2.21.1** shipped 2026-11-16 with app version 2.21.1 ([KEDA releases](https://github.com/kedacore/keda/releases), [charts releases](https://github.com/kedacore/charts/releases)). v2.21.1 includes the fix "Only manage HPAs owned by the ScaledObject". v2.21.0 has breaking changes that do not touch redis-streams (service-account token audience, Azure Pipelines, Temporal).
- **Compatibility matrix** ([KEDA cluster docs](https://keda.sh/docs/latest/operate/cluster/)), tested "N-2":

  | KEDA | Kubernetes |
  |---|---|
  | v2.21 | 1.34–1.36 |
  | v2.20 | 1.33–1.35 |
  | v2.19 | 1.32–1.34 |

- **KEDA's external metrics server.** Only one external-metrics server (`external.metrics.k8s.io`) can be active per cluster, and it must be KEDA's ([cluster docs](https://keda.sh/docs/latest/operate/cluster/)). k3s's metrics-server serves `metrics.k8s.io` (resource metrics), a different API, so there is no conflict.
- **KEDA resource use.** Each KEDA component requests 100m CPU and 100Mi memory, with limits of 1 CPU and 1000Mi ([cluster docs](https://keda.sh/docs/latest/operate/cluster/)). This fits the 10 CPU / 8 GB host.
- **Helm install** ([deploy docs](https://keda.sh/docs/latest/deploy/)):
  ```
  helm repo add kedacore https://kedacore.github.io/charts
  helm repo update
  helm install keda kedacore/keda --namespace keda --create-namespace
  ```
  Add `--version 2.21.1` to pin. The YAML alternative is `kubectl apply --server-side -f https://github.com/kedacore/keda/releases/download/v2.21.0/keda-2.21.0.yaml`, but the docs page links 2.21.0.
- **k3s.** The channel server shows `stable` = `latest` = **v1.37.3+k3s1**. The `v1.36` channel is v1.36.7+k3s1, `v1.35` is v1.35.11+k3s1, and `v1.34` is v1.34.13+k3s1 ([update.k3s.io channels](https://update.k3s.io/v1-release/channels), [k3s releases](https://github.com/k3s-io/k3s/releases)). v1.37.3+k3s1 bundles metrics-server v0.9.1. Docker Hub has both `rancher/k3s:v1.36.7-k3s1` and `rancher/k3s:v1.37.3-k3s1`.
- **k3d.** The latest release is **v5.9.0** (2026-06-02) ([k3d releases](https://github.com/k3d-io/k3d/releases)). Its default k3s image is baked in at build time: the Makefile curls the k3s `stable` channel and injects it via ldflags ([k3d v5.9.0 Makefile](https://github.com/k3d-io/k3d/blob/v5.9.0/Makefile); source fallback `v1.32.5-k3s1` in [version.go](https://github.com/k3d-io/k3d/blob/v5.9.0/version/version.go)). The k3d v5.9.0 default is therefore whatever was stable in June 2026, which is not verified here; check it with `k3d version`. `k3d cluster create` accepts `-i/--image`, `--k3s-arg ARG@NODEFILTER` and `--registry-create NAME[:HOST][:HOSTPORT]` ([k3d cluster create](https://k3d.io/stable/usage/commands/k3d_cluster_create/)).
- **Verdict.**
  - KEDA 2.21 on k3s **1.37 is outside the tested matrix**, and so are older k3d defaults such as 1.32.
  - **Pin `--image rancher/k3s:v1.36.7-k3s1`**, which is inside 2.21's 1.34–1.36 range.
  - Alternatively, accept 1.37 as untested; KEDA 2.22 will presumably add it.

### 5. metrics-server on k3s/k3d and what the CPU HPA needs

- **Bundled.** k3s deploys `coredns`, `traefik`, `local-storage` and **`metrics-server`** as packaged AddOns. They can be disabled with `--disable` (comma-separated or repeated), and disabled AddOns are actively uninstalled ([k3s packaged components](https://docs.k3s.io/installation/packaged-components); [k3s server CLI](https://docs.k3s.io/cli/server)).
- **Under k3d.** k3d runs k3s in Docker and only disables components if you pass `--k3s-arg "--disable=...@server:*"`, as in the [k3d FAQ](https://k3d.io/stable/faq/faq/) examples. metrics-server is therefore present by default. k3d's docs do not state this explicitly; confirm with `kubectl top nodes` (see Open questions).
- **CPU HPA requirements** ([K8s HPA docs](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/)):
  - **CPU requests are required.** Utilization is "a percentage of the equivalent resource request". If any container lacks a request, "CPU utilization for the Pod will not be defined and the autoscaler will not take any action for that metric." Set `resources.requests.cpu` on every container in the worker pod, including sidecars.
  - **Use `autoscaling/v2`** with `metrics: [{type: Resource, resource: {name: cpu, target: {type: Utilization, averageUtilization: N}}}]`, plus the same `behavior` block as KEDA.
  - **No scale to zero on CPU.** Scale-to-zero "is not available for resource metrics (such as CPU or memory utilization)". `minReplicas: 0` requires an object or external metric (HPAScaleToZero, beta and on by default only from 1.37). The CPU baseline must use `minReplicas: 1`.
  - **Startup CPU handling.** `--horizontal-pod-autoscaler-cpu-initialization-period` (default 5 min) and `--horizontal-pod-autoscaler-initial-readiness-delay` (default 30 s) make the HPA set aside CPU samples from pods that are not yet ready, or whose sample predates readiness. Give workers a readiness probe that passes quickly. Unready pods are assumed to use 0% on scale-up, which dampens scale-up.
  - **Tolerance.** The ratio is ignored if it is within 0.1 of 1.0.
- **KEDA `cpu` trigger.** KEDA also has a `cpu` trigger, and its admission webhook requires requests for CPU/memory triggers. It also rejects CPU/memory-only triggers with `minReplicaCount: 0` ([admission webhooks](https://keda.sh/docs/latest/concepts/admission-webhooks/)). For a baseline, a **plain HPA** is cleaner: it is the standard mechanism and has no KEDA dependency.
- **Do not run both at once.**
  - KEDA's webhook rejects a ScaledObject whose target "is already autoscaled by another other sources (other ScaledObject or HPA)" ([admission webhooks](https://keda.sh/docs/latest/concepts/admission-webhooks/)).
  - The webhook validates ScaledObjects, not HPAs. Creating a plain HPA *after* the ScaledObject is therefore probably not blocked (inference; see Open questions), and two HPAs would fight over `replicas`.
  - Between arms, `kubectl delete` the ScaledObject or the HPA first. Deleting a ScaledObject leaves the replica count where it was unless `advanced.restoreToOriginalReplicaCount: true` ([spec](https://keda.sh/docs/latest/reference/scaledobject-spec/)). Reset `replicas` explicitly before each run.

## Recommendation

Assumptions: one task per agent at a time, `maxAgents = 8` (adjust as needed), and Redis 7+ (for example the `redis:7` or `redis:8` image). The worker creates the group with `XGROUP CREATE tasks workers $ MKSTREAM` (or `0`), never XDELs or trims undelivered entries, and uses `XAUTOCLAIM` to recover entries left pending by killed pods.

### Cluster and KEDA install

```bash
k3d cluster create swarm \
  --servers 1 --agents 2 \
  --image rancher/k3s:v1.36.7-k3s1 \
  --registry-create swarm-registry:0.0.0.0:5050
# optional, applies to BOTH arms equally (cluster-wide):
#   --k3s-arg "--kube-controller-manager-arg=horizontal-pod-autoscaler-sync-period=5s@server:*"

kubectl top nodes   # confirms bundled metrics-server works

helm repo add kedacore https://kedacore.github.io/charts
helm repo update
helm install keda kedacore/keda --namespace keda --create-namespace --version 2.21.1
```

### Worker Deployment (shared by both arms)

```yaml
# excerpt: identical in both arms
spec:
  replicas: 0            # KEDA arm; set to 1 before the CPU arm
  template:
    spec:
      containers:
      - name: worker
        image: k3d-swarm-registry:5050/worker:latest
        resources:
          requests: { cpu: 250m, memory: 256Mi }   # required for CPU HPA
          limits:   { cpu: 500m, memory: 512Mi }
        readinessProbe: { ... }                    # should pass quickly
```

With 8 × 250m = 2 CPU of requests, the swarm fits comfortably on 3 nodes sharing 10 CPU and 8 GB.

### KEDA arm: ScaledObject on waiting + in-flight

```yaml
apiVersion: keda.sh/v1alpha1
kind: ScaledObject
metadata:
  name: worker-redis          # <=54 chars
spec:
  scaleTargetRef:
    name: worker
  pollingInterval: 5          # 0->1 reaction; default 30
  cooldownPeriod: 60          # N->0 after last activity; default 300
  minReplicaCount: 0
  maxReplicaCount: 8          # maxAgents
  advanced:
    horizontalPodAutoscalerConfig:
      behavior:
        scaleDown:
          stabilizationWindowSeconds: 30   # default 300
          policies:
          - { type: Percent, value: 100, periodSeconds: 15 }
        scaleUp:
          stabilizationWindowSeconds: 0
          policies:
          - { type: Percent, value: 100, periodSeconds: 15 }
          - { type: Pods,    value: 4,   periodSeconds: 15 }
          selectPolicy: Max
    scalingModifiers:
      formula: "max(lag, 0) + pending"   # -1 (NULL lag) clamped to 0
      target: "1"                        # 1 task per agent
      activationTarget: "0"              # active when > 0
      metricType: AverageValue
  triggers:
  - type: redis-streams
    name: lag
    metadata:
      address: redis.default.svc.cluster.local:6379
      stream: tasks
      consumerGroup: workers
      lagCount: "1"                      # selects lag mode (Redis 7+)
      activationLagCount: "0"
  - type: redis-streams
    name: pending
    metadata:
      address: redis.default.svc.cluster.local:6379
      stream: tasks
      consumerGroup: workers
      pendingEntriesCount: "1"           # pending (PEL) mode
```

Notes:
- **Simpler fallback.** If `scalingModifiers` is not wanted, use only the `lag` trigger (`lagCount: "1"`, `activationLagCount: "0"`). Then set `cooldownPeriod` to at least the longest task duration, or agents can be scaled away mid-task.
- **Two triggers without a formula.** Two triggers without `scalingModifiers` make the HPA take the **max** of the two metrics, not the sum ([K8s HPA docs](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/), "the largest of the desired replica counts is chosen").

### CPU arm: plain HPA

```yaml
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: worker-cpu
spec:
  scaleTargetRef: { apiVersion: apps/v1, kind: Deployment, name: worker }
  minReplicas: 1              # CPU HPA cannot scale to 0
  maxReplicas: 8              # same maxAgents
  metrics:
  - type: Resource
    resource:
      name: cpu
      target: { type: Utilization, averageUtilization: 50 }
  behavior:                   # identical to the KEDA arm
    scaleDown:
      stabilizationWindowSeconds: 30
      policies:
      - { type: Percent, value: 100, periodSeconds: 15 }
    scaleUp:
      stabilizationWindowSeconds: 0
      policies:
      - { type: Percent, value: 100, periodSeconds: 15 }
      - { type: Pods,    value: 4,   periodSeconds: 15 }
      selectPolicy: Max
```

### Fairness checklist

- **Identical settings.** Use the same Deployment spec, resource requests, `maxReplicas`, `behavior` block, cluster and HPA sync period, and workload trace.
- **Switching arms.** Run `kubectl delete scaledobject worker-redis`, then `kubectl scale deploy/worker --replicas=1`, then `kubectl apply` the HPA. Do the reverse for the KEDA arm. Never let both exist at once.
- **Report the floor difference.** The CPU arm idles at 1 replica and KEDA at 0. This is an inherent difference, not a tuning error.
- **Expect weak CPU scaling for I/O-bound agents.** If agents mostly wait on LLM or API I/O, CPU utilization stays low and the CPU HPA may barely scale. That is a legitimate finding.
- **Report the CPU target and ramp-up.** State `averageUtilization` and consider a sensitivity run (for example at 30% vs 50%). Also note the 5-minute `cpu-initialization-period` effect on new pods.

## Open questions / unverified

- **metrics-server under k3d.** No k3d doc explicitly says it works with no extra flags. The inference rests on k3s packaging it and k3d passing through only the args you give. Verify with `kubectl top nodes`.
- **`max()` in the formula.** That `max(lag, 0)` is valid in KEDA's `expr` formula language was not verified against the expr-lang docs. If it is rejected, use `(lag < 0 ? 0 : lag) + pending` or drop the clamp and prevent NULL lag by never trimming or XDELing undelivered entries.
- **HPA created after a ScaledObject.** Whether KEDA blocks a plain HPA created after a ScaledObject already exists was not verified. The webhook doc only lists ScaledObject validations. Treat it as not blocked and enforce the order manually.
- **k3d v5.9.0 default image.** The exact default k3s image of the k3d v5.9.0 release binary was not verified, because it is injected at build time from the k3s stable channel. Check `k3d version`, or always pass `--image`.
- **KEDA on Kubernetes 1.37.** KEDA 2.21 on Kubernetes 1.37 is untested per the matrix. It is not known to be broken, just outside "N-2" testing.
- **Redis version in the project.** Not checked here. Lag mode hard-fails on Redis below 7.
- **Kubernetes HPA docs page.** The kubernetes.io page was read from its source markdown in `kubernetes/website` (main branch). The rendered page may lag or lead slightly.

## Sources

- https://keda.sh/docs/latest/scalers/redis-streams/
- https://github.com/kedacore/keda/blob/v2.21.1/pkg/scalers/redis_streams_scaler.go
- https://github.com/kedacore/keda/blob/v2.21.1/go.mod
- https://github.com/redis/go-redis/blob/v9.23.0/command.go
- https://keda.sh/docs/latest/reference/scaledobject-spec/
- https://keda.sh/docs/latest/concepts/scaling-deployments/
- https://keda.sh/docs/latest/concepts/admission-webhooks/
- https://keda.sh/docs/latest/operate/cluster/
- https://keda.sh/docs/latest/deploy/
- https://github.com/kedacore/keda/releases
- https://github.com/kedacore/charts/releases
- https://redis.io/docs/latest/commands/xinfo-groups/
- https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/ (source: https://github.com/kubernetes/website/blob/main/content/en/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale.md)
- https://github.com/kubernetes/website/blob/main/content/en/docs/reference/command-line-tools-reference/feature-gates/HPAScaleToZero.md
- https://docs.k3s.io/installation/packaged-components
- https://docs.k3s.io/cli/server
- https://github.com/k3s-io/k3s/releases
- https://update.k3s.io/v1-release/channels
- https://github.com/k3d-io/k3d/releases
- https://github.com/k3d-io/k3d/blob/v5.9.0/Makefile
- https://github.com/k3d-io/k3d/blob/v5.9.0/version/version.go
- https://k3d.io/stable/usage/commands/k3d_cluster_create/
- https://k3d.io/stable/faq/faq/
