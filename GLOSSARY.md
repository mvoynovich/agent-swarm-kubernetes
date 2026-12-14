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

**Goal**:
The prompt template from which a **Swarm**'s **Tasks** are generated, one per task index.
_Avoid_: Objective, instruction

**Mode**:
Whether a **Swarm**'s LLM calls go to the mock LLM or to the platform's live provider.
_Avoid_: Model, provider (those are platform settings, not chosen per **Swarm**)

## Lifecycle

**Seeding**:
Putting a **Swarm**'s **Tasks** on its queue after first recording how many there will be.
_Avoid_: Loading, enqueueing

**Phase**:
Where a **Swarm** is in its life: Pending, Running, Succeeded or BudgetExceeded.
_Avoid_: State, status

**Succeeded**:
The **Phase** of a **Swarm** in which every **Task** has a **Result**, ok or failed.
_Avoid_: Completed, done

**BudgetExceeded**:
The **Phase** of a **Swarm** that was stopped with **Tasks** still unfinished because its **Budget** ran out.
_Avoid_: Out of budget, failed

**Exhausted**:
Said of a **Budget** once the gateway has refused a call for lack of it, whether or not tokens remain on paper.
_Avoid_: Empty, used up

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

**Overshoot**:
Tokens a **Swarm** consumed beyond its **Budget**.
_Avoid_: Overrun, overspend

## Experiments

**Run**:
One execution of one configuration of an experiment.
_Avoid_: Trial, job

**Drained**:
A **Swarm** is drained when every **Task** has a **Result**.
_Avoid_: Empty (an empty queue can still have Tasks in flight)
