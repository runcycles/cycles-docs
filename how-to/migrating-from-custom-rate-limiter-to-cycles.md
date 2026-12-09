---
title: "Migrating from a Custom Rate Limiter to Cycles"
description: "Step-by-step migration guide: replace your custom Redis-based agent rate limiter with Cycles in 4 weeks. Includes code translation, shadow mode validation, and rollback plan."
---

# Migrating from a Custom Rate Limiter to Cycles

If you've built a custom rate limiter for your AI agents — Redis counters, per-provider spend tracking, manual cost tables — and you're hitting the walls described in [We Built a Custom Agent Rate Limiter. Here's Why We Stopped](/blog/we-built-a-custom-agent-rate-limiter-heres-why-we-stopped), this guide walks you through replacing it with Cycles.

The migration is **zero-risk** because Cycles runs in [shadow mode](/how-to/shadow-mode-in-cycles-how-to-roll-out-budget-enforcement-without-breaking-production) alongside your existing limiter. You validate before you cut over. If anything looks wrong, your old limiter is still enforcing.

**Timeline:** 4 weeks (1 week setup, 2 weeks shadow mode, 1 week cut-over + cleanup)

## Before you start

**You'll need:**
- Docker (for Cycles server + Redis)
- Your current rate limiter code (to compare behavior)
- An admin API key (created during setup)
- ~30 minutes for initial deployment

**Your existing limiter keeps running** throughout phases 1-3. You only disable it in phase 4 after Cycles is validated.

## Phase 1: Deploy Cycles alongside your existing limiter (days 1-2)

### Start the server

```bash
docker compose -f docker-compose.full-stack.yml up -d
```

See the [full deployment guide](/quickstart/deploying-the-full-cycles-stack) for details. The Cycles server runs on port 7878, the admin server on port 7979.

### Create your first tenant and API key

```bash
# Create a tenant matching your current user/org concept
curl -X POST http://localhost:7979/v1/admin/tenants \
  -H "X-Admin-API-Key: $ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -d '{"tenant_id": "acme-corp", "name": "Acme Corp"}'

# Create an API key for your application
curl -X POST http://localhost:7979/v1/admin/api-keys \
  -H "X-Admin-API-Key: $ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "tenant_id": "acme-corp",
    "name": "app-server",
    "permissions": ["reservations:create", "reservations:commit", "reservations:release", "reservations:extend", "reservations:list", "balances:read", "budgets:write"]
  }'
# Save the returned key_secret value — it won't be shown again
```

### Create a budget matching your current cap

Your limiter keeps one counter per user, so create one Cycles budget per user at the scope your code will send. The samples below send `tenant`, `workspace` and `agent` (the user ID), which derives the scope `tenant:acme-corp/workspace:production/agent:<user_id>`:

```bash
# Per-user cap of $50/month (1 USD = 100,000,000 microcents) for user u-123
SCOPE="tenant:acme-corp/workspace:production/agent:u-123"

curl -X POST http://localhost:7979/v1/admin/budgets \
  -H "Content-Type: application/json" \
  -H "X-Cycles-API-Key: $CYCLES_API_KEY" \
  -d '{
    "scope": "'"$SCOPE"'",
    "unit": "USD_MICROCENTS",
    "allocated": { "amount": 5000000000, "unit": "USD_MICROCENTS" }
  }'

# After the Phase 3 code is deployed: carry over what the user has
# spent this period (the value of budget:u-123 in Redis, here $12.50)
curl -X POST "http://localhost:7979/v1/admin/budgets/fund?scope=$SCOPE&unit=USD_MICROCENTS" \
  -H "Content-Type: application/json" \
  -H "X-Cycles-API-Key: $CYCLES_API_KEY" \
  -d '{
    "operation": "RESET_SPENT",
    "amount": { "amount": 5000000000, "unit": "USD_MICROCENTS" },
    "spent": { "amount": 1250000000, "unit": "USD_MICROCENTS" },
    "idempotency_key": "migrate-u-123-2026-12-09T10:00"
  }'
```

Script this for every user in your user registry, not only those with `cap:*` or `budget:*` keys: your limiter gives a user with no keys a default cap, but Cycles has no default. Use each user's own cap (`cap:<user_id>`, or the $50 default when it is unset) as `allocated` when creating the budget and as `amount` in `RESET_SPENT`, which sets the allocation as well as the spend.

Run the budget creation now, and the `RESET_SPENT` seeding right after the Phase 3 code is deployed, so that every call after the snapshot is mirrored. Seed in a quiet period: a call that finishes while you read Redis and reset the budget can be counted twice or lost. A day later, compare each user's Redis counter with the budget's `spent` and seed again any user whose values differ. Give each snapshot its own idempotency key (the example adds the snapshot time); reuse a key only to retry the same snapshot, because the same key with a different body is rejected.

Without a budget, a call for a user with nothing budgeted at any scope in its path gets `DENY` with `reason_code: BUDGET_NOT_FOUND` from `decide()` and `404 NOT_FOUND` from a live reservation. Create the budget when you create the user, before their first call, including users who sign up during the rollout. A budget at a parent scope such as `tenant:acme-corp/workspace:production` can add a shared ceiling, but it doesn't replace the per-user cap: a user without their own budget can spend everything left in it. Seed, reconcile and reset a parent budget like the user budgets, from the total spend it covers this period and at its own period boundary.

Where your limiter resets its counters at the start of a period, reset each user budget at the same moment with `RESET_SPENT` (omit `spent` to start the new period at zero), so the two ledgers stay on the same period. Likewise, when a user's cap changes during the shadow period, update their Cycles budget with `RESET_SPENT`, using the new cap as `amount` and the current Redis counter as `spent` (a capped shadow event can leave Cycles' spend behind Redis), or the agreement rate is measured against the wrong cap.

Scope identifiers should match `^[a-zA-Z0-9_.-]+$`, and the reference server rejects other values with `400 INVALID_REQUEST`. Creating a budget is stricter still: each ID must be 1–128 characters and start and end with a letter or digit, so `_alice` and `alice-` are rejected. Scope values are also lowercased, so `UserA` and `usera` would share one budget. If your user IDs are email addresses, contain `/` or `:`, or differ only by case, map each one to a stable ID that is unique after lowercasing (for example a database key or a hash), check for collisions before seeding, and use the same mapping for the budgets, the shadow checks and the live calls.

## Phase 2: Map your current system to Cycles

Before writing code, translate your existing concepts:

| Your custom rate limiter | Cycles equivalent |
|---|---|
| Redis counter per user | Budget at the user's [scope](/how-to/understanding-tenants-scopes-and-budgets-in-cycles) (`…/agent:<user_id>`) |
| `GET balance → check → INCRBY` | [Reserve](/glossary#reservation) (atomic, no TOCTOU) |
| Report actual cost after call | [Commit](/glossary#commit) (reconciles estimate vs actual) |
| Cancel a pending operation | [Release](/glossary#release) (returns held budget) |
| Per-provider spend tracking | Multi-scope budgets (one per provider, or single aggregate) |
| Manual cost estimate table | `estimate` field on reservation |
| "Overspend by 10% OK" policy | `ALLOW_WITH_OVERDRAFT` [overage policy](/how-to/choosing-the-right-overage-policy) |
| Hard deny at cap | `REJECT` overage policy |
| Per-user monthly cap | Per-user budget, reset with the admin fund endpoint's `RESET_SPENT` at each period start |
| Alert on threshold | [Webhook events](/protocol/webhook-event-delivery-protocol) (`budget.exhausted`) |
| No action-level control | [RISK_POINTS](/how-to/assigning-risk-points-to-agent-tools) budgets |
| No retry deduplication | [Idempotency keys](/glossary#idempotency-key) on every operation |

## Phase 3: Dual-write in shadow mode (weeks 1-2)

This is the critical phase. Your existing limiter keeps enforcing. Cycles runs alongside in shadow mode, logging what it *would* do.

A shadow check is only meaningful if Cycles sees the same spend your limiter sees. `decide()` evaluates a request without reserving or charging anything, so on its own the Cycles balance never moves and every check runs against a full budget. After each call your limiter allowed, record the actual cost in Cycles with `create_event()`, so the shadow budget drains at the same rate as your real one.

### Install the Python client

```bash
pip install runcycles
```

### Add Cycles calls next to your existing limiter

**Before (your custom limiter only):**

```python
import redis

r = redis.Redis()

def check_and_charge(user_id, estimated_cost):
    balance = int(r.get(f"budget:{user_id}") or 0)
    cap = int(r.get(f"cap:{user_id}") or 5_000_000_000)
    if balance + estimated_cost > cap:
        raise Exception("Budget exceeded")
    # ... do the LLM call ...
    actual_cost = get_actual_cost()
    r.incrby(f"budget:{user_id}", actual_cost)
```

**After (dual-write with Cycles in shadow mode):**

```python
import redis
from runcycles import (
    CyclesConfig, CyclesClient, DecisionRequest, EventCreateRequest,
    CommitOveragePolicy, Subject, Action, Amount, Unit
)
import logging
import uuid

log = logging.getLogger("cycles.shadow")
r = redis.Redis()

config = CyclesConfig(
    base_url="http://localhost:7878",
    api_key="cyc_live_...",
    tenant="acme-corp",
)
client = CyclesClient(config)

ACTION = Action(kind="llm.completion", name="gpt-4o")

def cycles_id(user_id):
    # Replace with your mapping (see Phase 1). Use it only for Cycles;
    # Redis keys keep the original user_id.
    return str(user_id)

def shadow_subject(user_id):
    return Subject(tenant="acme-corp", workspace="production", agent=cycles_id(user_id))

def check_and_charge(user_id, estimated_cost, cycles_estimate):
    # cycles_estimate: what you'll reserve after cut-over (Phase 4's
    # estimate_of). Shadow-checking with it tells you how live enforcement
    # will decide; your limiter keeps using its own estimated_cost.
    call_id = str(uuid.uuid4())

    # Your existing limiter still decides
    balance = int(r.get(f"budget:{user_id}") or 0)
    cap = int(r.get(f"cap:{user_id}") or 5_000_000_000)
    limiter_allows = balance + estimated_cost <= cap

    # Cycles shadow check: decide() evaluates without reserving anything.
    # A denial comes back as decision="DENY" in a 200 response.
    cycles_decision = "ERROR"
    try:
        response = client.decide(DecisionRequest(
            idempotency_key=f"decide-{call_id}",
            subject=shadow_subject(user_id),
            action=ACTION,
            estimate=Amount(unit=Unit.USD_MICROCENTS, amount=cycles_estimate),
        ))
        if response.is_success:
            cycles_decision = response.get_body_attribute("decision")
        else:
            log.warning("cycles shadow decide failed call_id=%s status=%s",
                        call_id, response.status)
    except Exception as e:
        # A shadow check failure must never block your app
        log.warning("cycles shadow decide failed call_id=%s: %s", call_id, e)

    # Log both decisions so you can measure agreement
    log.info("shadow call_id=%s user=%s limiter=%s cycles=%s",
             call_id, user_id, "ALLOW" if limiter_allows else "DENY", cycles_decision)

    if not limiter_allows:
        raise Exception("Budget exceeded")

    # ... do the LLM call ...
    actual_cost = get_actual_cost()

    # Your existing limiter records actual spend
    r.incrby(f"budget:{user_id}", actual_cost)

    # Mirror the same spend into Cycles so later shadow checks see it.
    # ALLOW_IF_AVAILABLE never rejects for insufficient funds: once the
    # shadow budget runs out it charges what remains, which you want to observe.
    try:
        response = client.create_event(EventCreateRequest(
            idempotency_key=f"event-{call_id}",
            subject=shadow_subject(user_id),
            action=ACTION,
            actual=Amount(unit=Unit.USD_MICROCENTS, amount=actual_cost),
            overage_policy=CommitOveragePolicy.ALLOW_IF_AVAILABLE,
        ))
        if not response.is_success:
            log.warning("cycles shadow event failed call_id=%s status=%s",
                        call_id, response.status)
        else:
            charged = response.get_body_attribute("charged")
            if charged and charged["amount"] < actual_cost:
                log.info("cycles shadow budget exhausted call_id=%s charged=%s actual=%s",
                         call_id, charged["amount"], actual_cost)
    except Exception as e:
        # A timeout leaves the outcome unknown; retrying with the same
        # idempotency key is safe and cannot charge twice.
        log.warning("cycles shadow event failed call_id=%s: %s", call_id, e)
```

Seed each user budget from the limiter first (Phase 1), or the two ledgers disagree from day one.

The paired decisions are logged at `INFO` on the `cycles.shadow` logger, and Python's default level is `WARNING`. Set `logging.getLogger("cycles.shadow").setLevel(logging.INFO)`, make sure a handler writes it to your logs, and confirm a `shadow call_id=` line appears before you start the observation period. A failed `create_event` leaves the shadow budget under-charged, so count those failures next to the agreement rate.

### What to watch during shadow mode

Run for **1-2 weeks** and compare:

| Metric | What to check |
|---|---|
| **Agreement rate** | Over calls where `decide()` succeeded, how often does Cycles admit (`ALLOW` or `ALLOW_WITH_CAPS`) exactly when your limiter does? (should be >95%) |
| **False denials** | Did Cycles deny something your limiter allowed? (indicates budget too tight) |
| **Missed denials** | Did your limiter deny something Cycles would have allowed? (indicates your limiter is tighter) |
| **Errors** | How many decide or event calls failed? Count them separately; they are not decisions |
| **Decision latency** | How much time does the Cycles call add? (expect ~5ms p50 for decide) |

If agreement is <90%, your Cycles budget needs adjusting before cut-over.

Shadow checks don't see concurrency. Two overlapping calls can both pass `decide()` before either one's event lands, while live reservations would hold the first estimate and deny the second. Agreement measured in shadow mode therefore overstates agreement for bursty, concurrent traffic. Expect more denials than shadow mode predicted for users who run calls in parallel, and watch denial rates closely in the first days after cut-over.

## Phase 4: Cut over (week 3)

When shadow mode looks good (>95% agreement, no surprises), reconcile once more, because a shadow event that failed since the last check would otherwise become spendable budget. In a maintenance window (or one batch of users at a time), pause new calls and let in-flight calls and their shadow events finish, compare each user's Cycles `spent` and `allocated` with their Redis counter and current cap, seed again any user where either differs (`RESET_SPENT`, new idempotency key), and resume with enforcement. Also save each reconciled Redis counter (by key) at this point, and from now on keep a durable record of each call's actual cost (counter key, period, amount), written next to the Redis increment. A rollback rebuilds each counter from the two: the saved opening value plus the costs recorded since. Then switch Cycles from shadow to enforcement with the `@cycles` decorator. It reserves the estimate before the call, commits the actual cost after it, and releases the hold if the call raises. It also extends the reservation while a slow call runs, retries a commit that fails in transit, records the spend as an event if the reservation expired before the commit, and commits the estimate if the actual cost can't be computed. A hand-written `create_reservation()` / `commit_reservation()` path has to do all of that itself; see [Programmatic client](/how-to/choosing-the-right-integration-pattern#pattern-4-programmatic-client) if you need one.

### Step 1: Wrap the call and remove the shadow calls

Delete the Phase 3 `decide()` and `create_event()` calls in the same change. The decorator commits each call's cost itself, so a leftover event charges every call twice.

```python
import time
import openai
from runcycles import cycles, get_cycles_context, set_default_client

set_default_client(client)  # the client from Phase 3

# Placeholder prices in microcents per token (1 USD = 100,000,000)
INPUT_PRICE, OUTPUT_PRICE = 250, 1_000

def estimate_of(prompt: str, max_tokens: int, user_id: str) -> int:
    # Conservative upper bound: a byte-level tokenizer produces no more
    # tokens than the prompt has UTF-8 bytes; +20 covers message overhead.
    # Use the model's tokenizer for a tighter estimate. An underestimate
    # can admit a call that costs more than the remaining budget.
    input_tokens = len(prompt.encode("utf-8")) + 20
    return input_tokens * INPUT_PRICE + max_tokens * OUTPUT_PRICE

def cost_of(response) -> int:
    # Price the call from the provider's reported usage
    usage = response.usage
    return usage.prompt_tokens * INPUT_PRICE + usage.completion_tokens * OUTPUT_PRICE

@cycles(
    estimate=estimate_of,
    actual=cost_of,
    action_kind="llm.completion",
    action_name="gpt-4o",
    workspace="production",
    # Resolved per call from the function's arguments, so each call
    # charges that user's budget
    agent=lambda prompt, max_tokens, user_id: cycles_id(user_id),
)
def call_llm(prompt: str, max_tokens: int, user_id: str):
    # An ALLOW_WITH_CAPS decision carries caps; honor them before the call
    ctx = get_cycles_context()
    if ctx and ctx.has_caps():
        if ctx.caps.max_steps_remaining == 0:
            # Raising before the call makes the decorator release the hold
            raise RuntimeError("Cycles allowed no further steps")
        if ctx.caps.cooldown_ms:
            time.sleep(ctx.caps.cooldown_ms / 1000)
        if ctx.caps.max_tokens is not None:
            max_tokens = min(max_tokens, ctx.caps.max_tokens)
    # Return the whole response so `actual` can read its usage
    return openai.chat.completions.create(
        model="gpt-4o",
        messages=[{"role": "user", "content": prompt}],
        max_tokens=max_tokens,
    )
```

### Step 2: Disable the old limiter check, keep its counter

Keep incrementing the old Redis counter until you're past the point where you might roll back. From cut-over on, make cap changes in Cycles (the admin fund endpoint's `RESET` operation sets a new allocation) and mirror them to `cap:<user_id>` through the rollback window; a cap changed only in Redis no longer limits anything. If you re-enable the old limiter mid-period against a counter that stopped at cut-over, every user gets the spend since cut-over back.

```python
import uuid
from runcycles import BudgetExceededError

def check_and_charge(user_id, prompt, max_tokens):
    # OLD LIMITER check — disabled, kept as comment for rollback
    # estimated_cost = <your limiter's original estimate>
    # balance = int(r.get(f"budget:{user_id}") or 0)
    # cap = int(r.get(f"cap:{user_id}") or 5_000_000_000)
    # if balance + estimated_cost > cap:
    #     raise Exception("Budget exceeded")

    try:
        response = call_llm(prompt, max_tokens, user_id=user_id)
    except BudgetExceededError:
        raise Exception("Budget exceeded")

    # Keep the old counter current through the rollback window. Redis gets
    # the full actual cost; Cycles may have charged less if the commit was
    # capped at the remaining balance (ALLOW_IF_AVAILABLE).
    try:
        actual = cost_of(response)
    except Exception:
        # The decorator committed the estimate in this case; match it
        actual = estimate_of(prompt, max_tokens, user_id)

    # Durable cost record first (your database or log pipeline); a rollback
    # rebuilds the Redis counters from these records. Key it by a stable
    # call ID so a retried write can't record the cost twice.
    call_id = str(uuid.uuid4())
    period = current_period()
    counter_key = f"budget:{user_id}"  # the counter this call charges
    try:
        record_cost(call_id=call_id, counter_key=counter_key,
                    period=period, amount=actual)
    except Exception:
        # The call already ran and was charged in Cycles: don't fail it.
        # This log line is the recovery source for the missing record.
        log.error("cost record failed call_id=%s counter=%s period=%s amount=%s",
                  call_id, counter_key, period, actual)

    try:
        r.incrby(counter_key, actual)
    except redis.RedisError:
        # Don't fail (and invite a retry of) a call that already ran and
        # was charged in Cycles; log it and reconcile before any rollback
        log.error("legacy counter update failed counter=%s amount=%s", counter_key, actual)
    return response.choices[0].message.content
```

`BudgetExceededError` covers the usual denial. Other refusals, such as `OverdraftLimitExceededError`, `DebtOutstandingError` or a transport error, raise their own `CyclesError` subclasses; decide per type whether to fail closed or open (see [degradation paths](/how-to/how-to-think-about-degradation-paths-in-cycles-deny-downgrade-disable-or-defer)).

## Phase 5: Cleanup (week 4)

- Remove commented-out limiter code and the Phase 4 Redis counter write, and deploy that everywhere before deleting any keys (a running old version would recreate them)
- Remove the old Redis keys by exact name (`budget:<user_id>` and `cap:<user_id>` for each user in your registry). Don't delete by pattern: Cycles stores its own budgets under keys that also start with `budget:` (for example `budget:tenant:acme-corp/...`), and a `budget:*` sweep on a shared Redis would delete them
- Consider adding [RISK_POINTS](/how-to/assigning-risk-points-to-agent-tools) budget for action control
- Set up [webhook integrations](/how-to/webhook-integrations) (PagerDuty, Slack)
- Review [common budget patterns](/how-to/common-budget-patterns) for multi-tenant, per-workflow structures

## Rollback plan

Until the Phase 5 cleanup, you can revert to your old limiter at any point. Before cut-over, just remove or disable the Cycles calls: your limiter is still enforcing. After cut-over:

1. Pause new calls and let in-flight calls finish.
2. Bring the Redis counters up to date. First add the `cost record failed` log entries to your cost records, de-duplicated by `call_id` (a write that timed out may have succeeded). For every counter with spend since cut-over, compute it from the current period's cost records (plus the saved cut-over counter only if cut-over happened in the current period), compare it with the live Redis value, and correct the difference. Phase 4 Step 2 keeps the counters close, but a failed or interrupted increment leaves a gap, and a timed-out increment may have applied anyway, so compare rather than replaying failures. A worker that crashes after the provider call but before the cost record leaves no trace in either; if you need exact counters, also check them against the provider's usage reports. A Cycles budget's `spent` is not a reliable source: `ALLOW_IF_AVAILABLE` can charge less than the actual cost, and a parent-scope budget is shared by many users.
3. Re-enable the old limiter code (uncomment), and switch the Cycles calls back to shadow mode (`client.decide()` before the call and `client.create_event()` after it) or remove them.
4. Resume traffic.

Reverting Cycles does not touch your Redis counters. After Phase 5 removes the Redis keys, a rollback must first restore each user's cap and current-period spend; otherwise the old limiter starts everyone at zero spend with the default cap.

## What you gain after migration

| Capability | Custom limiter | After migration (Cycles) |
|---|---|---|
| Atomic budget check | No (TOCTOU race) | Yes (atomic Lua script) |
| Cross-provider budget | Manual per-provider tracking | Single scope hierarchy |
| Retry deduplication | No | Idempotency keys on every operation |
| Action-level risk control | No | RISK_POINTS budgets |
| Webhook alerts | Custom implementation | Built-in (51 registered event types across 7 categories, PagerDuty/Slack) |
| Multi-tenant isolation | Manual Redis key prefixing | Built-in scope hierarchy |
| Delegation attenuation | No | Explicit child ledgers plus orchestrator-owned tool/depth restrictions |
| Shadow mode validation | No | `decide()` endpoint for shadow evaluation |
| Graceful degradation | No | ALLOW_WITH_CAPS with tool denylists |

## Common migration questions

**Can I migrate one agent at a time?**
Yes, if each agent has its own counter in your limiter. Give it its own Cycles scope (this guide uses the `agent` field for the user, so put the agent in another field such as `workflow`), and migrate it on its own; unmigrated agents keep using the old limiter. Agents that share a counter have to move together, for the same reason as providers below.

**What if my budget periods don't match?**
Use the admin API to reset budgets on your schedule: `POST /v1/admin/budgets/fund?scope={scope}&unit={unit}` with a `RESET_SPENT` operation (clears `spent` for the new period). This can be triggered from a cron job. For migrations where you need to import a customer mid-period with existing consumption, `RESET_SPENT` also accepts an optional `spent` field to set the starting consumption explicitly.

**Do I need to migrate all providers at once?**
No. You can start with one provider (e.g., OpenAI) and add others incrementally. Each reservation specifies the provider via the `action` field, but `action` doesn't select a budget. If each provider has its own per-user cap, give each its own scope below the user (for example `toolset:openai`, seeded from that provider's counter); otherwise all providers charge the same `agent:<user_id>` budget. If the providers share one per-user counter in your limiter, though, the shadow and cut-over steps assume Cycles sees all of that spend: shadow every provider's calls into Cycles, and cut over all of a user's providers together. If one provider enforces in Cycles while another still checks Redis, each sees only part of the spend and the user can overspend the shared cap.

**What about historical spend data?**
Cycles starts fresh. Keep your old Redis data for comparison during shadow mode. After migration is complete, the old data can be archived or deleted.

**What if Cycles server goes down?**
Your application code should handle reservation failures gracefully. If the reserve call fails, decide whether to fail-safe (block the action) or fail-open (allow the action without enforcement). See [degradation paths](/how-to/how-to-think-about-degradation-paths-in-cycles-deny-downgrade-disable-or-defer) for patterns.

## Next steps

- [Full Stack Deployment Guide](/quickstart/deploying-the-full-cycles-stack) — detailed server setup
- [Python Client Quickstart](/quickstart/getting-started-with-the-python-client) — SDK reference
- [Common Budget Patterns](/how-to/common-budget-patterns) — per-tenant, per-workflow, per-run structures
- [Assigning RISK_POINTS to Tools](/how-to/assigning-risk-points-to-agent-tools) — add action authority after cost control
- [Shadow Mode Rollout](/how-to/shadow-mode-in-cycles-how-to-roll-out-budget-enforcement-without-breaking-production) — detailed shadow mode guide

## Related concepts

- [AI agent action control: hard limits on side effects](/blog/ai-agent-action-control-hard-limits-side-effects)
- [Agent delegation chains and authority attenuation](/blog/agent-delegation-chains-authority-attenuation-not-trust-propagation)
- [Graceful degradation patterns](/blog/when-budget-runs-out-graceful-degradation-patterns-for-ai-agents)
