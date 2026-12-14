# Agent Swarm Platform

A multi-tenant platform where teams submit swarms of LLM agents that work through a queue of tasks under a token budget.

## Tenancy

**Team**:
A tenant of the platform. Each **Team** owns its **Swarms** and shares rate limits across them.
_Avoid_: Tenant, org, namespace (the namespace is how a Team is realised, not the concept)

**Swarm**:
One **Team**'s batch of **Tasks**, worked by a pool of **Agents** under one **Budget**, and identified by `team/name`.
_Avoid_: Job, run, workload

**Agent**:
One worker that pulls **Tasks** from its **Swarm** and calls the LLM through the gateway.
_Avoid_: Bot, pod (a pod hosts an Agent)

## Work

**Task**:
One unit of work in a **Swarm**: a prompt with a token ceiling, identified by a task ID that is unique within the **Swarm**.
_Avoid_: Job, message, request

**Result**:
The single stored outcome of a **Task**, either ok or failed. A **Task** has at most one **Result**.
_Avoid_: Output, response

**Duplicate attempt**:
A second attempt to store a **Result** for a **Task** that already has one. It is counted, never stored.
_Avoid_: Duplicate result

**Poison task**:
A **Task** that keeps failing past the delivery limit. It is closed with a failed **Result** so the **Swarm** can finish.
_Avoid_: Dead letter

## Cost

**Budget**:
The total tokens (prompt plus completion, counted equally) a **Swarm** may consume across all its LLM calls. Once exhausted, it stays exhausted.
_Avoid_: Quota (a quota limits pods and CPU, not tokens), limit

**Enforcement mode**:
How a **Budget** is enforced: by **Reservation**, by counting after each call (post-call), or by **Agents** reporting their own usage (self-report). One mode applies to the whole platform at a time.
_Avoid_: Budget mode, policy

**Reservation**:
A hold on part of a **Budget**, sized to the most a call could consume, taken before the call is made. A call whose reservation does not fit is refused.
_Avoid_: Lock, pre-charge

**Settlement**:
Replacing a **Reservation** with what the call actually consumed, or releasing it if the call failed.
_Avoid_: Refund, reconciliation (reserved for the **Spend cap**)

**Overshoot**:
Tokens a **Swarm** actually consumed beyond its **Budget**.
_Avoid_: Overspend, overrun

**Spend cap**:
A platform-wide ceiling on money spent with live LLM providers, separate from any **Budget**.
_Avoid_: Budget, global budget
