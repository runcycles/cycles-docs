---
title: "Building a Multi-Tenant AI SaaS with Cycles"
description: "End-to-end guide for building a multi-tenant AI SaaS with per-customer budget isolation, plan-tier quotas, customer onboarding, and operational monitoring using Cycles."
---

# Building a Multi-Tenant AI SaaS with Cycles

This guide walks through building a multi-tenant AI SaaS where each customer gets independent budget isolation, plan-tier quotas, and real-time cost visibility. It covers architecture decisions, customer onboarding automation, per-tenant middleware, and operational monitoring.

For individual API details, see [Tenant Management](/how-to/tenant-creation-and-management-in-cycles), [Budget Allocation](/how-to/budget-allocation-and-management-in-cycles), and [Scope Derivation](/protocol/how-scope-derivation-works-in-cycles).

## Architecture: tenant-per-customer

Each customer in your SaaS maps to a Cycles tenant. This gives you:

- **Complete blast-radius isolation** — one customer's runaway agent cannot affect others
- **Independent budget enforcement** — each tenant has its own budget hierarchy
- **Separate API keys** — cryptographic isolation at the protocol level
- **Per-tenant observability** — costs, usage, and denials scoped by customer

```
Your SaaS
├── Customer: Acme Corp        → Tenant: acme
│   ├── Production             → Workspace: prod
│   │   ├── Support bot        → Agent: support-bot
│   │   └── Research agent     → Agent: researcher
│   └── Staging                → Workspace: staging
├── Customer: Globex           → Tenant: globex
│   ├── Production             → Workspace: prod
│   └── Development            → Workspace: dev
```

The full scope hierarchy is: `tenant → workspace → app → workflow → agent → toolset`. Use as many or as few levels as you need — [scope derivation](/protocol/how-scope-derivation-works-in-cycles) handles gap-skipping automatically.

## Plan tiers with budget limits

Map your pricing tiers to budget allocations:

| Plan | Monthly budget | Overdraft | Max agents |
|------|---------------|-----------|------------|
| Free | $5 (500,000,000 microcents) | None | 1 |
| Pro | $50 (5,000,000,000 microcents) | $5 overdraft | 5 |
| Enterprise | $500 (50,000,000,000 microcents) | $50 overdraft | Unlimited |

When a customer hits their budget limit, the next live reservation fails with `409 BUDGET_EXCEEDED` (a `/v1/decide` or dry-run check returns `DENY`). Your application decides what happens: show an upgrade prompt, queue the request, or degrade to a cheaper model. See [Degradation Paths](/how-to/how-to-think-about-degradation-paths-in-cycles-deny-downgrade-disable-or-defer) for patterns.

## Customer onboarding workflow

When a new customer signs up, create their tenant, API key, and initial budget. This is a one-time setup via the Admin API, all of it with the admin key: budget calls made with `X-Admin-API-Key` act on behalf of the tenant named by `tenant_id`. A tenant API key cannot do this, because it can only manage budgets in its own tenant, and the new customer's key doesn't exist until step 2. The examples use the customer ID as the tenant ID, which must be 3 to 64 lowercase letters, digits or hyphens and start and end with a letter or digit (budget scopes require that). Validate it before creating the tenant.

### Python

```python
import httpx

ADMIN_URL = "http://localhost:7979"  # Admin Server
ADMIN_KEY = "your-admin-api-key"

# Every onboarding call uses the admin key. Budget calls name the tenant
# with tenant_id (in the body for create, in the query for fund).
admin_headers = {"X-Admin-API-Key": ADMIN_KEY, "Content-Type": "application/json"}

def onboard_customer(customer_id: str, plan: str) -> dict:
    """Create tenant, API key, and budget for a new customer."""

    # 1. Create the tenant (uses admin key)
    tenant_resp = httpx.post(f"{ADMIN_URL}/v1/admin/tenants", headers=admin_headers, json={
        "tenant_id": customer_id,
        "name": f"Customer {customer_id}",
        "metadata": {"plan": plan},
    })
    tenant_resp.raise_for_status()

    # 2. Create an API key for the tenant (uses admin key)
    key_resp = httpx.post(f"{ADMIN_URL}/v1/admin/api-keys", headers=admin_headers, json={
        "tenant_id": customer_id,
        "name": f"{customer_id}-runtime-key",
        "permissions": [
            "reservations:create", "reservations:commit",
            "reservations:release", "reservations:extend",
            "reservations:list", "balances:read",
        ],
    })
    key_resp.raise_for_status()
    api_key = key_resp.json()["key_secret"]  # returned once: store it in your secret store

    # 3. Create and fund the budget ledger (admin key, on behalf of the tenant)
    budgets = {
        "free":       {"amount": 500_000_000, "overdraft": 0},
        "pro":        {"amount": 5_000_000_000, "overdraft": 500_000_000},
        "enterprise": {"amount": 50_000_000_000, "overdraft": 5_000_000_000},
    }
    plan_budget = budgets[plan]

    scope = f"tenant:{customer_id}"

    # Create the budget ledger
    httpx.post(f"{ADMIN_URL}/v1/admin/budgets", headers=admin_headers, json={
        "tenant_id": customer_id,
        "scope": scope,
        "unit": "USD_MICROCENTS",
        "allocated": {"amount": 0, "unit": "USD_MICROCENTS"},
    }).raise_for_status()

    # Fund it
    httpx.post(
        f"{ADMIN_URL}/v1/admin/budgets/fund",
        params={"scope": scope, "unit": "USD_MICROCENTS", "tenant_id": customer_id},
        headers=admin_headers,
        json={
            "operation": "CREDIT",
            "amount": {"amount": plan_budget["amount"], "unit": "USD_MICROCENTS"},
            "idempotency_key": f"onboard-{customer_id}",
        },
    ).raise_for_status()

    # Set overdraft limit if applicable
    # (PATCH /v1/admin/budgets accepts only X-Admin-API-Key)
    if plan_budget["overdraft"] > 0:
        httpx.patch(
            f"{ADMIN_URL}/v1/admin/budgets",
            params={"scope": scope, "unit": "USD_MICROCENTS"},
            headers=admin_headers,
            json={
                "overdraft_limit": {"amount": plan_budget["overdraft"], "unit": "USD_MICROCENTS"},
                "commit_overage_policy": "ALLOW_WITH_OVERDRAFT",
            },
        ).raise_for_status()

    return {"tenant_id": customer_id, "api_key": api_key, "plan": plan}
```

### TypeScript

```typescript
const ADMIN_URL = "http://localhost:7979";
const ADMIN_KEY = "your-admin-api-key";

// Every onboarding call uses the admin key. Budget calls name the tenant
// with tenant_id (in the body for create, in the query for fund).
const adminHeaders = {
  "X-Admin-API-Key": ADMIN_KEY,
  "Content-Type": "application/json",
};

async function check(resp: Response, step: string): Promise<Response> {
  if (!resp.ok) throw new Error(`${step} failed: ${resp.status} ${await resp.text()}`);
  return resp;
}

interface OnboardResult {
  tenantId: string;
  apiKey: string;
  plan: string;
}

async function onboardCustomer(
  customerId: string,
  plan: "free" | "pro" | "enterprise",
): Promise<OnboardResult> {
  // 1. Create the tenant (uses admin key)
  const tenantResp = await fetch(`${ADMIN_URL}/v1/admin/tenants`, {
    method: "POST",
    headers: adminHeaders,
    body: JSON.stringify({
      tenant_id: customerId,
      name: `Customer ${customerId}`,
      metadata: { plan },
    }),
  });
  await check(tenantResp, "Tenant creation");

  // 2. Create an API key for the tenant (uses admin key)
  const keyResp = await fetch(`${ADMIN_URL}/v1/admin/api-keys`, {
    method: "POST",
    headers: adminHeaders,
    body: JSON.stringify({
      tenant_id: customerId,
      name: `${customerId}-runtime-key`,
      permissions: [
        "reservations:create", "reservations:commit",
        "reservations:release", "reservations:extend",
        "reservations:list", "balances:read",
      ],
    }),
  });
  await check(keyResp, "API key creation");
  // Returned once: store it in your secret store.
  const { key_secret: apiKey } = await keyResp.json();

  // 3. Create and fund the budget ledger (admin key, on behalf of the tenant)
  const budgets = {
    free:       { amount: 500_000_000, overdraft: 0 },
    pro:        { amount: 5_000_000_000, overdraft: 500_000_000 },
    enterprise: { amount: 50_000_000_000, overdraft: 5_000_000_000 },
  };
  const planBudget = budgets[plan];
  const scope = `tenant:${customerId}`;

  // Create the budget ledger
  await check(await fetch(`${ADMIN_URL}/v1/admin/budgets`, {
    method: "POST",
    headers: adminHeaders,
    body: JSON.stringify({
      tenant_id: customerId,
      scope,
      unit: "USD_MICROCENTS",
      allocated: { amount: 0, unit: "USD_MICROCENTS" },
    }),
  }), "Budget creation");

  // Fund it
  const fundQuery = new URLSearchParams({ scope, unit: "USD_MICROCENTS", tenant_id: customerId });
  await check(await fetch(`${ADMIN_URL}/v1/admin/budgets/fund?${fundQuery}`, {
    method: "POST",
    headers: adminHeaders,
    body: JSON.stringify({
      operation: "CREDIT",
      amount: { amount: planBudget.amount, unit: "USD_MICROCENTS" },
      idempotency_key: `onboard-${customerId}`,
    }),
  }), "Budget funding");

  // PATCH /v1/admin/budgets accepts only X-Admin-API-Key
  if (planBudget.overdraft > 0) {
    const patchQuery = new URLSearchParams({ scope, unit: "USD_MICROCENTS" });
    await check(await fetch(`${ADMIN_URL}/v1/admin/budgets?${patchQuery}`, {
      method: "PATCH",
      headers: adminHeaders,
      body: JSON.stringify({
        overdraft_limit: { amount: planBudget.overdraft, unit: "USD_MICROCENTS" },
        commit_overage_policy: "ALLOW_WITH_OVERDRAFT",
      }),
    }), "Overdraft setup");
  }

  return { tenantId: customerId, apiKey, plan };
}
```

## Per-tenant request context

Every Cycles call for a customer must use that customer's tenant **and** that tenant's API key: the server rejects a subject whose `tenant` differs from the key's tenant with 403 `FORBIDDEN`. Derive the tenant from the authenticated user's customer account, never from a request header or other value the caller controls, and keep one client per tenant built from the key you stored at onboarding.

### FastAPI

```python
import os
from fastapi import Depends, HTTPException
from runcycles import AsyncCyclesClient, CyclesConfig

_clients: dict[str, AsyncCyclesClient] = {}

def client_for(tenant: str) -> AsyncCyclesClient:
    """One client per tenant, created on first use."""
    if tenant not in _clients:
        _clients[tenant] = AsyncCyclesClient(CyclesConfig(
            base_url=os.environ["CYCLES_BASE_URL"],
            api_key=load_tenant_api_key(tenant),  # from your secret store
            tenant=tenant,
        ))
    return _clients[tenant]

def current_tenant(user=Depends(get_current_user)) -> str:
    # get_current_user is your authentication dependency. The customer
    # account the user belongs to determines the Cycles tenant.
    if not user.customer or not user.customer.cycles_tenant:
        raise HTTPException(status_code=403, detail="no customer account")
    return str(user.customer.cycles_tenant)
```

### Express

```typescript
import { Request, Response, NextFunction } from "express";
import { CyclesClient, CyclesConfig } from "runcycles";

const clients = new Map<string, CyclesClient>();

export async function clientFor(tenant: string): Promise<CyclesClient> {
  let client = clients.get(tenant);
  if (!client) {
    client = new CyclesClient(new CyclesConfig({
      baseUrl: process.env.CYCLES_BASE_URL!,
      apiKey: await loadTenantApiKey(tenant), // from your secret store
      tenant,
    }));
    clients.set(tenant, client);
  }
  return client;
}

// Runs after your authentication middleware (for example Passport), which sets req.user.
async function tenantContext(req: Request, res: Response, next: NextFunction) {
  const user = req.user as { cyclesTenant?: string } | undefined;
  if (!user?.cyclesTenant) {
    return res.status(401).json({ error: "unauthenticated" });
  }
  res.locals.tenant = user.cyclesTenant;
  res.locals.cycles = await clientFor(user.cyclesTenant);
  next();
}

app.use("/api", tenantContext);
```

### Using tenant in Cycles calls

The `@cycles` decorator takes its client when the function is decorated, and fills `tenant` from that client's config. Build one decorated function per tenant and environment, and cache it:

```python
import functools
from runcycles import cycles

# The environment this deployment serves, chosen on the server (for
# example from deployment config), never from the request. It must name
# a workspace you funded (see Per-workspace environment isolation below):
# a workspace without a budget is skipped, not denied.
APP_WORKSPACE = {"production": "prod", "staging": "staging", "development": "dev"}[
    os.environ["APP_ENV"]
]

@functools.cache
def chat_for(tenant: str, workspace: str):
    @cycles(
        client=client_for(tenant),
        estimate=2_000_000,
        action_kind="llm.completion",
        action_name="gpt-4o",
        # Charges tenant:<tenant>/workspace:<workspace> as well as the
        # tenant budget (see Per-workspace environment isolation below).
        workspace=workspace,
    )
    async def call(prompt: str) -> dict:
        ...
    return call

@app.post("/chat")
async def chat(prompt: str, tenant: str = Depends(current_tenant)):
    return await chat_for(tenant, APP_WORKSPACE)(prompt)
```

If you rotate a tenant's key, replace its client and clear the cache (`chat_for.cache_clear()`), and keep the old key valid until calls already in flight have committed.

Or with the programmatic client, use the tenant's client and the same tenant in the subject:

```python
from runcycles import Subject

client = client_for(tenant)
subject = Subject(tenant=tenant, workspace=APP_WORKSPACE, agent="support-bot")
```

## Per-workspace environment isolation

Split each tenant's budget across environments to prevent staging and development from consuming production budget:

```python
WORKSPACE_SPLIT = {"prod": 0.80, "staging": 0.15, "dev": 0.05}

def setup_workspace_budgets(customer_id: str, total_budget: int):
    """Split tenant budget: 80% prod, 15% staging, 5% dev."""
    for workspace, share in WORKSPACE_SPLIT.items():
        amount = int(total_budget * share)
        scope = f"tenant:{customer_id}/workspace:{workspace}"

        # Create the workspace budget ledger (admin key, on behalf of the tenant)
        httpx.post(f"{ADMIN_URL}/v1/admin/budgets", headers=admin_headers, json={
            "tenant_id": customer_id,
            "scope": scope,
            "unit": "USD_MICROCENTS",
            "allocated": {"amount": 0, "unit": "USD_MICROCENTS"},
        }).raise_for_status()

        # Fund it
        httpx.post(
            f"{ADMIN_URL}/v1/admin/budgets/fund",
            params={"scope": scope, "unit": "USD_MICROCENTS", "tenant_id": customer_id},
            headers=admin_headers,
            json={
                "operation": "CREDIT",
                "amount": {"amount": amount, "unit": "USD_MICROCENTS"},
                "idempotency_key": f"ws-{customer_id}-{workspace}",
            },
        ).raise_for_status()
```

Now development runaway loops burn the dev budget ($0.25), not the production budget ($4.00).

## Plan upgrades and downgrades

When a customer changes plans, adjust their budget.

The billing helpers in this section and the next assume your billing system delivers each event once and in order for a given customer, for example by processing a customer's events one at a time and recording the last one applied. Cycles' funding idempotency keys only protect against retries within 24 hours; they don't order events or recover a request whose response was lost.

```python
def plan_ledgers(customer_id: str, amount: int) -> dict[str, int]:
    """The tenant ledger plus its workspace ledgers, each with its share of amount.
    Drop the workspace entries if you don't split budgets by workspace."""
    ledgers = {f"tenant:{customer_id}": amount}
    for workspace, share in WORKSPACE_SPLIT.items():
        ledgers[f"tenant:{customer_id}/workspace:{workspace}"] = int(amount * share)
    return ledgers

def change_plan(customer_id: str, new_plan: str, change_id: str):
    """Set every ledger's ceiling to the new plan, for upgrades and downgrades.

    RESET sets allocated to exactly the new amount and keeps what has been
    spent, so applying it twice, or after another change, can't over-fund.
    Apply plan-change events in order, and pass the billing event's ID as
    change_id.
    """
    budgets = {
        "free": 500_000_000,
        "pro": 5_000_000_000,
        "enterprise": 50_000_000_000,
    }
    for scope, amount in plan_ledgers(customer_id, budgets[new_plan]).items():
        httpx.post(
            f"{ADMIN_URL}/v1/admin/budgets/fund",
            params={"scope": scope, "unit": "USD_MICROCENTS", "tenant_id": customer_id},
            headers=admin_headers,
            json={
                "operation": "RESET",
                "amount": {"amount": amount, "unit": "USD_MICROCENTS"},
                "idempotency_key": f"plan-{scope}-{change_id}",
                "reason": f"Plan change to {new_plan}",
            },
        ).raise_for_status()

    # Update tenant metadata
    httpx.patch(
        f"{ADMIN_URL}/v1/admin/tenants/{customer_id}",
        headers=admin_headers,
        json={"metadata": {"plan": new_plan}},
    ).raise_for_status()
```

A downgrade lowers the ceiling right away; if the customer has already spent more than the new plan allows, further reservations are denied until the next reset. At the start of each billing cycle, `RESET_SPENT` clears the previous period's consumption and sets the plan's allocation in one step.

## Monthly budget reset

At the start of each billing period, reset budgets to the plan allocation with `RESET_SPENT`:

```python
def monthly_reset(customer_id: str, plan: str, period: str):
    """Reset every ledger of a tenant for a billing period, e.g. period="2026-07".

    Take period from the billing event, not the current date. The server
    remembers funding idempotency keys for a limited time, so record the
    latest period applied to each ledger in your own database and skip a
    period that is not newer: a late redelivery would otherwise clear
    spend made since the first reset.
    """
    budgets = {"free": 500_000_000, "pro": 5_000_000_000, "enterprise": 50_000_000_000}

    for scope, amount in plan_ledgers(customer_id, budgets[plan]).items():
        last = last_reset_period(scope)  # your own database
        if last is not None and period <= last:
            continue
        httpx.post(
            f"{ADMIN_URL}/v1/admin/budgets/fund",
            params={"scope": scope, "unit": "USD_MICROCENTS", "tenant_id": customer_id},
            headers=admin_headers,
            json={
                "operation": "RESET_SPENT",
                "amount": {"amount": amount, "unit": "USD_MICROCENTS"},
                "idempotency_key": f"reset-{scope}-{period}",
                "reason": "Monthly billing period reset",
            },
        ).raise_for_status()
        record_reset_period(scope, period)
```

Run this from a cron job or billing system webhook. `RESET_SPENT` sets allocated to the new amount and clears spent to 0 (debt and active reservations carry forward); emits a `budget.reset_spent` event that your dashboards can route as a period-boundary signal distinct from ceiling adjustments.

## Customer-facing usage dashboard

Expose per-tenant budget data so customers can see their own usage. The query uses the signed-in customer's tenant and that tenant's key, so it can only return that customer's ledgers:

```python
from fastapi import Depends
from fastapi.responses import JSONResponse

@app.get("/api/usage")
async def usage(tenant: str = Depends(current_tenant)):
    response = await client_for(tenant).get_balances(tenant=tenant)
    if not response.is_success:
        return JSONResponse({"error": "Failed to fetch usage"}, status_code=500)

    balances = response.body.get("balances", [])
    return {
        "tenant": tenant,
        "balances": [
            {
                "scope": b.get("scope"),
                "allocated": b.get("allocated", {}).get("amount"),
                "spent": b.get("spent", {}).get("amount"),
                "remaining": b.get("remaining", {}).get("amount"),
                "unit": b.get("allocated", {}).get("unit"),
                "is_over_limit": b.get("is_over_limit", False),
            }
            for b in balances
        ],
    }
```

## Handling budget exhaustion gracefully

When a customer hits their limit, your application should degrade gracefully rather than crash:

```python
from runcycles import BudgetExceededError

async def handle_request(prompt: str, tenant: str) -> dict:
    try:
        return await chat_for(tenant, APP_WORKSPACE)(prompt)
    except BudgetExceededError:
        # Option 1: Return a friendly error
        return {
            "content": None,
            "error": "budget_exceeded",
            "message": "You've used your monthly AI budget. Upgrade your plan or wait for the next billing cycle.",
            "upgrade_url": f"/billing/upgrade?tenant={tenant}",
        }
```

For more strategies, see [Degradation Paths](/how-to/how-to-think-about-degradation-paths-in-cycles-deny-downgrade-disable-or-defer):

| Strategy | When to use |
|----------|-------------|
| **Show upgrade prompt** | Free-tier users hitting limits |
| **Queue for later** | Batch workloads that can wait |
| **Downgrade model** | Use a cheaper model (GPT-4o-mini instead of GPT-4o) |
| **Cache responses** | Repeat queries that have been answered before |
| **Disable feature** | Turn off expensive features while keeping basic ones |

## Suspending and closing tenants

When a customer churns or violates terms, suspend or close their tenant:

```python
def suspend_customer(customer_id: str):
    """Suspend: blocks new reservations, allows existing to complete."""
    httpx.patch(f"{ADMIN_URL}/v1/admin/tenants/{customer_id}", headers=admin_headers, json={
        "status": "SUSPENDED",
    }).raise_for_status()

def close_customer(customer_id: str):
    """Close: blocks all operations. Irreversible."""
    httpx.patch(f"{ADMIN_URL}/v1/admin/tenants/{customer_id}", headers=admin_headers, json={
        "status": "CLOSED",
    }).raise_for_status()
```

**SUSPENDED** blocks new reservations but lets in-flight work complete. **CLOSED** blocks everything and is irreversible. Use `SUSPENDED` first to allow graceful wind-down.

## Monitoring per-tenant health

Set up alerts for per-tenant budget exhaustion using [Webhook Integrations](/how-to/webhook-integrations):

```python
# Example: Slack alert when a tenant crosses 80% budget utilization
# Configure via Admin API webhook:
# POST /v1/admin/webhooks
# {
#   "url": "https://hooks.slack.com/services/...",
#   "event_types": ["budget.threshold_crossed"],
#   "thresholds": {"budget_utilization": [0.80]}
# }
```

Key metrics to monitor per tenant:

| Metric | Alert threshold | Action |
|--------|----------------|--------|
| Budget utilization | > 80% | Notify customer, suggest upgrade |
| Budget utilization | > 95% | Internal alert, prepare for denial |
| Denial rate | > 10% | Customer likely hitting limits — outreach |
| Tenant status | SUSPENDED | Investigate, notify billing team |

See [Monitoring and Alerting](/how-to/monitoring-and-alerting) for PromQL queries and Grafana dashboards.

## Troubleshooting

### Common multi-tenant mistakes

**IDs that differ only in case.** The runtime lowercases scope values when it derives budget scopes, so `workspace:TeamA` and `workspace:teama` resolve to the same ledger. Use workspace IDs that are unique after lowercasing, such as UUIDs. Tenant IDs are lowercase already: the admin server rejects others at tenant creation.

**Tenant taken from the request.** A tenant read from a header, query parameter or request body lets a caller choose which customer pays. Derive it from the authenticated user's customer account.

**Shared API key across tenants.** Each API key is bound to one tenant, and a subject for any other tenant gets 403 `FORBIDDEN`. Use each tenant's own key, as in [Per-tenant request context](#per-tenant-request-context).

**Budget allocated at wrong scope.** If you allocate budget at `tenant:acme` but your agents report with `tenant:acme/workspace:prod`, the workspace-level budget is missing and enforcement is skipped at that level. Allocate at the levels you want to enforce.

## Key points

- **One tenant per customer.** Map each SaaS customer to a Cycles tenant for complete budget isolation.
- **Plan tiers map to budget allocations.** Free, Pro, Enterprise plans differ in allocated budget and overdraft limits.
- **Automate onboarding.** Create tenant, API key, and budget in a single workflow when a customer signs up, using the admin key with `tenant_id` for the budget calls.
- **Derive the tenant from authentication.** Scope every Cycles call to the signed-in customer's tenant, using that tenant's API key; never trust a tenant from the request itself.
- **Reset monthly.** Use `RESET_SPENT` at billing-cycle boundaries (clears spent for the new period). Reserve `RESET` for plan-ceiling changes — it preserves spent.
- **Degrade gracefully.** When budget is exhausted, show upgrade prompts or switch to cheaper models.
- **Monitor per-tenant.** Alert on budget thresholds before customers are affected.

## Next steps

- [Tenant Creation and Management](/how-to/tenant-creation-and-management-in-cycles) — Admin API for tenant lifecycle
- [Budget Allocation and Management](/how-to/budget-allocation-and-management-in-cycles) — credit, debit, reset operations
- [Scope Derivation](/protocol/how-scope-derivation-works-in-cycles) — how budget hierarchies work
- [API Key Management](/how-to/api-key-management-in-cycles) — per-tenant key creation and permissions
- [Degradation Paths](/how-to/how-to-think-about-degradation-paths-in-cycles-deny-downgrade-disable-or-defer) — strategies for budget exhaustion
- [Webhook Integrations](/how-to/webhook-integrations) — per-tenant alerting via Slack, PagerDuty
- [Common Budget Patterns](/how-to/common-budget-patterns) — reusable budget recipes
- [Monitoring and Alerting](/how-to/monitoring-and-alerting) — operational dashboards
