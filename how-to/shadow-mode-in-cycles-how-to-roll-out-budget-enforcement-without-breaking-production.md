---
title: "Shadow Mode in Cycles: How to Roll Out Budget Enforcement Without Breaking Production"
description: "Use shadow mode to evaluate Cycles budget policies against real traffic without blocking execution, then safely transition to enforcement."
---

# Shadow Mode in Cycles: How to Roll Out Budget Enforcement Without Breaking Production

Most teams do not struggle with the idea of budget enforcement.

They struggle with the rollout.

They know autonomous systems can loop, retry, fan out across tools, and create unbounded cost or side effects. They know rate limits and dashboards are not enough.

But they also know that hard enforcement can break production if the policy is wrong.

That is why shadow mode matters.

Shadow mode lets a team evaluate Cycles policies against real traffic **without yet blocking execution**.

It is how you move from theory to production safely.

## Why shadow mode is necessary

In practice, most teams do not know the correct budget thresholds on day one.

They may have good instincts, but they usually do not yet know:

- how much a typical workflow actually consumes
- how often retries happen
- which workflows are naturally bursty
- which tenants have unusual usage patterns
- how often expensive tool paths are taken
- how much estimated usage differs from actual usage

If you enforce too early, you risk false denials, broken workflows, frustrated users, and emergency rollback.

If you never enforce at all, you stay stuck in observability mode forever.

Shadow mode is the bridge between those two states.

## What shadow mode is

In the Cycles protocol, shadow mode is enabled by setting `dry_run: true` on a reservation request. The server evaluates the same reservation and budget logic it would use in enforcement mode, but instead of blocking execution, it returns what **would have happened**—the decision, caps, and affected scopes—in the response. No balances are modified, no reservation is created, and no commit or release is required.

The current reference server emits `reservation.denied` for a denied dry-run or `decide` evaluation, and an enabled evidence pipeline may retain a signed evaluation artifact. It does not emit a corresponding allowed lifecycle event or know the eventual external outcome. Record every response and actual outcome in the application when you need a complete shadow dataset.

That means your system can answer questions like:

- would this action have been allowed?
- which scope would have denied it?
- how often would this execution exceed a workflow ledger mapped to its run ID?
- which tenants are consistently near their limits?
- how accurate are our estimates versus actual usage recorded by the application?

In other words, shadow mode gives you production-grade policy feedback without introducing production-grade disruption.

The protocol's v0.1.26 admin extension previews tenant-level `observe_mode` fields. The current v0.1.25.x server accepts those fields for forward compatibility but does not apply fleet-wide shadow semantics or emit observed decisions from them. Use per-request `dry_run: true` and application-side logging today.

Cycles' standard budget hierarchy is `tenant → workspace → app → workflow → agent → toolset`. If you want a separate ledger for each run, map the run ID to `subjects.workflow`; putting a run ID only in `dimensions` adds attribution but does not create a budget scope.

## Running shadow checks from application code

Shadow mode only works if your existing code keeps running. Don't use the `dry_run` / `dryRun` option of the `@cycles` decorator, `withCycles` or the `@Cycles` annotation for it. With that option set, the wrapper sends a dry-run reservation and returns a dry-run result **instead of calling your function**, and a would-deny decision raises the client's denial exception. A production call wrapped that way stops running.

Instead, queue the dry-run reservation as a background side call and make the unchanged call right away; the check logs the response when it completes. The check must never block or fail the request. A queued check sees the ledger when the server evaluates it, so live reservations made while it waits can change its decision. The samples take the subject from the client configuration, so set the tenant your API key belongs to (`CYCLES_TENANT`, or `cycles.tenant` in Spring) next to the base URL and API key; with no subject field set, every check returns `400 INVALID_REQUEST`. Each check is tagged with an application call ID: log the same ID with the call's actual usage so you can join the two.

::: code-group
```python [Python]
import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from runcycles import (
    Action, Amount, CyclesClient, CyclesConfig, ReservationCreateRequest, Subject, Unit,
)

logger = logging.getLogger("cycles.shadow")
_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="cycles-shadow")
_slots = threading.BoundedSemaphore(64)  # checks queued or running at once

client: CyclesClient | None
try:
    config = CyclesConfig.from_env()
    client = CyclesClient(config)
    # The subject the enforced wrappers will fill from the config
    SUBJECT = Subject(
        tenant=config.tenant, workspace=config.workspace, app=config.app,
        workflow=config.workflow, agent=config.agent, toolset=config.toolset,
    )
except Exception:
    logger.exception("shadow checks disabled: Cycles client not configured")
    client = None

def shadow_check(call_id: str, action_name: str, estimate: int) -> None:
    """Log what enforcement would decide. Never raises."""
    if client is None:
        return
    try:
        res = client.create_reservation(ReservationCreateRequest(
            idempotency_key=f"shadow-{call_id}",
            subject=SUBJECT,
            action=Action(kind="llm.completion", name=action_name),
            estimate=Amount(unit=Unit.USD_MICROCENTS, amount=estimate),
            dry_run=True,
        ))
        if res.is_success:
            logger.info("shadow call_id=%s decision=%s reason=%s scopes=%s", call_id,
                        res.get_body_attribute("decision"),
                        res.get_body_attribute("reason_code"),
                        res.get_body_attribute("affected_scopes"))
        else:
            logger.warning("shadow call_id=%s failed: %s %s", call_id, res.status, res.error_message)
    except Exception:
        logger.exception("shadow call_id=%s error", call_id)

def submit_shadow_check(call_id: str, action_name: str, estimate: int) -> None:
    """Queue a check in the background; skip it when too many are pending."""
    if client is None or not _slots.acquire(blocking=False):
        return
    try:
        future = _pool.submit(shadow_check, call_id, action_name, estimate)
    except RuntimeError:  # pool shut down
        _slots.release()
        return
    future.add_done_callback(lambda _: _slots.release())

def answer(prompt: str) -> str:
    call_id = str(uuid.uuid4())
    submit_shadow_check(call_id, "openai:gpt-4o", 2_000_000)  # off the request path
    response = call_openai(prompt)  # unchanged
    log_usage(call_id, response.usage)  # your usage telemetry, tagged with the same ID
    return response.choices[0].message.content
```
```typescript [TypeScript]
import { CyclesClient, CyclesConfig } from "runcycles";

const client: CyclesClient | undefined = (() => {
  try {
    return new CyclesClient(CyclesConfig.fromEnv());
  } catch (err) {
    console.warn("shadow checks disabled: Cycles client not configured", err);
    return undefined;
  }
})();

// The subject the enforced wrappers will fill from the config
const cfg = client?.config;
const SUBJECT = Object.fromEntries(
  (["tenant", "workspace", "app", "workflow", "agent", "toolset"] as const)
    .filter((f) => cfg?.[f])
    .map((f) => [f, cfg?.[f]]),
);

/** Log what enforcement would decide. Never throws. */
async function shadowCheck(callId: string, actionName: string, estimate: number): Promise<void> {
  if (!client) return;
  try {
    // The client posts wire-format (snake_case) bodies verbatim
    const res = await client.createReservation({
      idempotency_key: `shadow-${callId}`,
      subject: SUBJECT,
      action: { kind: "llm.completion", name: actionName },
      estimate: { amount: estimate, unit: "USD_MICROCENTS" },
      dry_run: true,
    });
    if (res.isSuccess) {
      console.log("shadow", callId, res.body?.decision, res.body?.reason_code, res.body?.affected_scopes);
    } else {
      console.warn("shadow check failed:", callId, res.status, res.errorMessage);
    }
  } catch (err) {
    console.warn("shadow check error:", callId, err);
  }
}

const MAX_IN_FLIGHT = 64;
let inFlight = 0;

/** Start a check without awaiting it; skip it when too many are pending. */
function startShadowCheck(callId: string, actionName: string, estimate: number): void {
  if (!client || inFlight >= MAX_IN_FLIGHT) return;
  inFlight++;
  void shadowCheck(callId, actionName, estimate).finally(() => {
    inFlight--;
  });
}

async function answer(prompt: string) {
  const callId = crypto.randomUUID();
  startShadowCheck(callId, "openai:gpt-4o", 2_000_000); // off the request path
  const response = await callOpenAI(prompt); // unchanged
  logUsage(callId, response.usage); // your usage telemetry, tagged with the same ID
  return response.choices[0].message.content;
}
```
```java [Java (Spring Boot)]
import io.runcycles.client.java.spring.client.CyclesClient;
import io.runcycles.client.java.spring.config.CyclesProperties;
import io.runcycles.client.java.spring.model.*;
import jakarta.annotation.PreDestroy;
import java.util.Map;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.stereotype.Component;

@Component
public class ShadowCheck {
    private static final Logger log = LoggerFactory.getLogger(ShadowCheck.class);
    private final CyclesClient cyclesClient;   // null when Cycles is not configured
    private final CyclesProperties props;
    // Two workers, at most 256 queued checks; a full queue drops the check
    private final ThreadPoolExecutor executor = new ThreadPoolExecutor(
        2, 2, 0L, TimeUnit.MILLISECONDS, new ArrayBlockingQueue<>(256),
        new ThreadPoolExecutor.DiscardPolicy());

    public ShadowCheck(ObjectProvider<CyclesClient> client, ObjectProvider<CyclesProperties> props) {
        this.cyclesClient = client.getIfAvailable();
        this.props = props.getIfAvailable();
    }

    /**
     * Queue a check off the request thread. Never blocks or throws.
     * callId: a UUID, also logged with the call's actual usage.
     */
    public void submit(String callId, String actionName, long estimate) {
        if (cyclesClient == null || props == null) return;
        executor.execute(() -> check(callId, actionName, estimate));
    }

    private void check(String callId, String actionName, long estimate) {
        try {
            CyclesResponse<Map<String, Object>> res = cyclesClient.createReservation(
                ReservationCreateRequest.builder()
                    .idempotencyKey("shadow-" + callId)
                    // The subject @Cycles fills from the cycles.* properties
                    .subject(Subject.builder()
                        .tenant(props.getTenant()).workspace(props.getWorkspace())
                        .app(props.getApp()).workflow(props.getWorkflow())
                        .agent(props.getAgent()).toolset(props.getToolset())
                        .build())
                    .action(new Action("llm.completion", actionName, null))
                    .estimate(new Amount(Unit.USD_MICROCENTS, estimate))
                    .dryRun(true)
                    .build());
            if (res.is2xx()) {
                Map<String, Object> body = res.getBody();
                log.info("shadow callId={} decision={} reason={} scopes={}",
                    callId, body.get("decision"), body.get("reason_code"), body.get("affected_scopes"));
            } else {
                log.warn("shadow callId={} failed: {} {}", callId, res.getStatus(), res.getErrorMessage());
            }
        } catch (RuntimeException e) {
            log.warn("shadow callId={} error", callId, e);
        }
    }

    @PreDestroy
    void shutdown() {
        executor.shutdown();
    }
}
```
:::

Each sample runs the check in the background with a fixed limit on pending checks and skips the check when the limit is reached, so a slow Cycles server can't delay requests or pile up work. The Python sample logs decisions at `INFO` on the `cycles.shadow` logger, and Python's default level is `WARNING`, so set that logger to `INFO` and make sure a handler writes it to your application logs. In Java, call `shadowCheck.submit(callId, "openai:gpt-4o", 2_000_000L)` before the unchanged call, with `callId = UUID.randomUUID().toString()` logged next to the call's usage (the idempotency key it builds must stay within 256 characters). With the starter on the classpath, `cycles.base-url` and `cycles.api-key` are required at startup; to run without Cycles, add `io.runcycles.client.java.spring.autoconfigure.CyclesAutoConfiguration` to `spring.autoconfigure.exclude`, and `ShadowCheck` then skips every check.

Send the same subject, action and estimate the enforced call will use, or the shadow data won't predict enforcement. Keep these limits in mind when reading the results:

- **Dry runs consume nothing.** Each check sees the ledger as it is now, so a run whose calls each fit but together exceed the budget never shows a `DENY`: each check returns `ALLOW`, or `ALLOW_WITH_CAPS` where the scope has caps configured, so dry runs miss denials caused by cumulative spend. Per-run or per-tenant totals of estimates and actual usage are a useful screen. Estimating which call enforcement would have denied means replaying each scope's holds in order, which needs more than the samples log: for every call, its start time, scopes, estimate and unit (recorded before the check is queued), and its end time and outcome, including failures. The replay assumes each hold settles when its call ends; a hold that outlives the call, such as one whose commit is queued for retry, makes the result an approximation.
- **Missing budgets.** Once tenant-status checks pass (a fresh dry run for a closed tenant returns `decision: DENY` with `reason_code: TENANT_CLOSED`), if no scope in the subject's path has a budget, the dry run returns `decision: DENY` with `reason_code: BUDGET_NOT_FOUND`. A budget that exists only in another unit can return `400 UNIT_MISMATCH` instead.
- **Actual usage.** A dry run creates no reservation to commit, so log the call's actual usage next to the shadow response.

## What shadow mode is not

Shadow mode is not fake traffic.

It is not synthetic testing.

It is not a spreadsheet exercise.

It is not simply “log more metrics.”

It is real policy evaluation against real production behavior, with the difference that the outcome is observed instead of enforced.

That distinction matters.

Teams often think they can skip shadow mode by reading dashboards or replaying logs. Sometimes that helps, but it rarely captures the full reality of live autonomous execution, especially under retries, concurrency, and partial failure.

## The core idea

The Cycles control model is:

1. declare intent
2. reserve exposure
3. execute
4. commit actual usage or release the remainder

In shadow mode, the same model still runs conceptually, but reservation failures become **signals** rather than **hard stops**.

Instead of saying:

::: info
deny this action
:::

the system says:

::: info
this action would have been denied under the current policy
:::

That gives teams a safe way to tune policy before the consequences become user-facing.

## Why shadow mode matters for autonomous systems

Autonomous systems are harder to govern than simple request/response applications because behavior emerges over time.

The cost of a workflow is often not obvious from its starting point.

One execution may:

- call a model once and finish cheaply
- branch into multiple retrieval calls
- invoke several tools
- retry after partial failure
- recurse into additional steps
- continue running in the background

That means the correct budget boundaries are often learned empirically.

Shadow mode gives teams a way to learn those boundaries from reality instead of guessing.

## What teams should measure in shadow mode

A useful shadow rollout is not just “turn it on and watch logs.”

It should answer concrete questions.

### 1. Denial frequency

How often would actions have been denied?

This helps identify whether policy is too strict, too loose, or roughly calibrated.

### 2. Denial location

Which scope would have denied the action?

For example:

- tenant budget
- workflow budget
- workflow budget keyed by run ID

This shows whether the problem is broad account-level consumption or a local execution issue.

### 3. Estimate versus actual usage

How often are your reservations too high or too low?

If estimates are consistently inflated, you may create unnecessary policy pressure.  
If estimates are consistently too low, your controls may be less protective than expected.

Because a dry run creates no reservation to commit, record actual usage in application telemetry and join it to the logged dry-run response.

### 4. Workflow distribution

Which workflows consume the most exposure?  
Which ones are bursty?  
Which ones are stable?

This helps you decide where workflow-specific policies are worth adding.

### 5. Tenant distribution

Which tenants are close to limits?  
Which tenants have unusual patterns?  
Which ones would be most affected by enforcement?

This is especially important for multi-tenant platforms.

### 6. Runaway behavior indicators

Which runs show repeated retries, recursive tool usage, or unusually long chains of actions?

These are often the strongest signals that run-level limits need tuning.

## A practical rollout sequence

A safe shadow-mode rollout usually follows a progression.

### Phase 1: Instrument core actions

Start by evaluating the highest-value actions in shadow mode, such as:

- model calls
- expensive tool invocations
- side-effecting actions
- long-running workflow steps

Do not try to model every possible action on day one.

### Phase 2: Add the most important scopes

Start with a small set of budget scopes, usually:

- tenant
- workflow, optionally keyed by run ID

Those two often provide the clearest operational signal.

Workflow budgets can be added once you understand which process types deserve distinct treatment.

### Phase 3: Collect enough live behavior

Let the system observe enough real production traffic to expose variation.

The goal is not only to capture average behavior, but also:

- spikes
- retries
- partial failures
- unusual tenants
- edge-case workflows

### Phase 4: Review would-deny outcomes

Look at the actions that would have been denied.

Ask:

- would we actually want to stop this?
- should this degrade instead of deny?
- is the budget too strict?
- is the estimate too high?
- is a different scope the right boundary?

### Phase 5: Tune and repeat

Adjust policy, estimate strategy, or degradation logic.

Then continue observing until the system’s would-deny behavior matches operator intent closely enough to justify enforcement.

### Phase 6: Move selected paths to hard enforcement

You do not have to turn on enforcement everywhere at once.

A good rollout often begins with:

- the most expensive actions
- the most predictable workflows
- the most stable tenants
- the clearest runaway failure modes

That keeps the first production enforcement surface narrow and understandable.

## What good shadow-mode outcomes look like

A successful shadow period usually produces a few things.

### Clear budget boundaries

You begin to understand what reasonable tenant and workflow limits look like, including workflows keyed per execution when that mapping fits your application.

### Estimate quality improves

You learn whether your reservation estimates are directionally correct or need refinement.

### Denial logic becomes intentional

The team stops asking “what number should we pick?” and starts asking “what behavior do we want to allow, degrade, or stop?”

### Enforcement becomes safer

By the time hard enforcement begins, you have already seen the likely denial cases and adjusted policy accordingly.

That is the real value of shadow mode.

## Common mistakes in shadow rollouts

### Mistake 1: Treating shadow mode as a checkbox

Shadow mode is not useful unless someone reviews the results and tunes policy.

If nobody looks at the would-deny outcomes, shadow mode becomes passive logging.

### Mistake 2: Starting with too many scopes

If you begin with tenant, workspace, app, workflow, agent, and toolset scopes all at once, it becomes difficult to understand what is actually driving decisions.

Start small.

### Mistake 3: Using shadow mode forever

Shadow mode is a transition stage, not the destination.

Its purpose is to make enforcement safer, not to replace enforcement permanently.

### Mistake 4: Ignoring degradation paths

If every policy failure is treated as “allow everything in shadow, deny everything in prod,” you miss a major design opportunity.

Often the right outcome is not binary denial. It may be:

- switch to a smaller model
- disable a costly tool
- reduce concurrency
- move to read-only behavior
- end the run gracefully

Shadow mode should help design those paths too.

### Mistake 5: Looking only at averages

Average usage is not enough.

The important cases are often the long tail:

- the noisy tenant
- the runaway run
- the recursive workflow
- the bursty retry pattern

Those are the cases enforcement must handle well.

## How shadow mode supports trust

One of the hardest parts of introducing a new control layer is trust.

Application teams worry that governance will be too rigid.  
Platform teams worry that application teams will resist enforcement.  
Operators worry that a wrong policy will break production at the worst moment.

Shadow mode lowers that trust barrier.

It lets teams say:

- we are evaluating policy on real workloads
- we know what would have been denied
- we understand where the pressure points are
- we have tested the likely outcomes before turning on hard stops

That makes Cycles easier to adopt operationally.

## A strong first shadow policy

For many teams, a strong first rollout looks like this:

- evaluate **tenant budgets** in shadow mode
- evaluate **workflow budgets**, optionally keyed by run ID, in shadow mode
- instrument model calls and expensive tools
- log would-deny responses in the application
- compare estimates with actual usage from application telemetry
- review top offending runs and tenants
- add degradation rules before hard enforcement

This is a manageable first policy shape that gives useful signal quickly.

## When to leave shadow mode

A good rule is:

Move to hard enforcement when the shadow outcomes are no longer surprising.

That means:

- denial cases mostly match operator expectations
- estimates are directionally reliable
- major workflows have been observed sufficiently
- degradation paths are defined
- the team understands which scopes are responsible for decisions

When the policy is still producing confusing or obviously wrong results, stay in shadow and keep tuning.

When the policy starts behaving like the system you actually want, it is time to enforce.

## Summary

Shadow mode is how Cycles becomes operationally adoptable.

It lets teams evaluate real reservation and budget policy against real autonomous behavior without breaking production on day one.

That is critical because autonomous systems are hard to model perfectly in advance.

By using shadow mode, teams can:

- learn real consumption patterns
- tune tenant and workflow budgets, including per-execution workflow mappings
- refine estimate quality
- identify runaway behavior
- design degradation paths
- move to enforcement with far more confidence

That is how you roll out runtime authority safely.

## Next steps

To explore the Cycles stack:

- Read the [Cycles Protocol](https://github.com/runcycles/cycles-protocol)
- Run the [Cycles Server](https://github.com/runcycles/cycles-server)
- Manage budgets with [Cycles Admin](https://github.com/runcycles/cycles-server-admin)
- Integrate with Python using the [Python Client](/quickstart/getting-started-with-the-python-client)
- Integrate with TypeScript using the [TypeScript Client](/quickstart/getting-started-with-the-typescript-client)
- Integrate with Spring Boot or Spring AI using the [Spring Boot starter](https://github.com/runcycles/cycles-spring-boot-starter) or the [Spring AI starter](https://github.com/runcycles/cycles-spring-ai-starter)
- [AI Agent Cost Management: The Complete Guide](/blog/ai-agent-cost-management-guide) — the five-tier maturity model including shadow mode rollout
