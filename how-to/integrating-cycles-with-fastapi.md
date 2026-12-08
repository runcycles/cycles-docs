---
title: "Integrating Cycles with FastAPI"
description: "Add budget management to a FastAPI application using middleware, dependency injection, and per-customer budgets with Cycles."
---

# Integrating Cycles with FastAPI

This guide shows how to add budget management to a FastAPI application using middleware, dependency injection, per-customer budgets, and exception handling.

## Prerequisites

```bash
pip install runcycles fastapi uvicorn
```

```bash
export CYCLES_BASE_URL="http://localhost:7878"
export CYCLES_API_KEY="your-api-key"   # create via Admin Server — see note below
export CYCLES_TENANT="acme"
```

> **Need an API key?** Create one via the Admin Server — see [Deploy the Full Stack](/quickstart/deploying-the-full-cycles-stack#step-3-create-an-api-key) or [API Key Management](/how-to/api-key-management-in-cycles).

## Client lifecycle

Use FastAPI's lifespan to manage the `AsyncCyclesClient`:

```python
from contextlib import asynccontextmanager
from fastapi import FastAPI
from runcycles import AsyncCyclesClient, CyclesConfig, set_default_client

@asynccontextmanager
async def lifespan(app: FastAPI):
    client = AsyncCyclesClient(CyclesConfig.from_env())
    set_default_client(client)
    app.state.cycles_client = client
    yield
    await client.aclose()

app = FastAPI(lifespan=lifespan)
```

Setting the default client means `@cycles`-decorated functions work without passing `client=` explicitly.

## Exception handlers

Convert Cycles exceptions into appropriate HTTP responses:

```python
from fastapi import Request
from fastapi.responses import JSONResponse
from runcycles import BudgetExceededError, CyclesProtocolError

@app.exception_handler(BudgetExceededError)
async def budget_exceeded_handler(request: Request, exc: BudgetExceededError):
    return JSONResponse(
        status_code=402,
        content={
            "error": "budget_exceeded",
            "message": "Insufficient budget for this request.",
            "retry_after_ms": exc.retry_after_ms,
        },
    )

@app.exception_handler(CyclesProtocolError)
async def protocol_error_handler(request: Request, exc: CyclesProtocolError):
    status = 429 if exc.is_retryable() else 503
    return JSONResponse(
        status_code=status,
        content={
            "error": str(exc.error_code),
            "message": str(exc),
            "retry_after_ms": exc.retry_after_ms,
        },
    )
```

## Preflight dependency

Use `client.decide()` to check budget before processing expensive requests. This avoids starting work that will be denied. Running the check as a dependency, rather than as HTTP middleware, means it runs after authentication and sees the same customer as the route:

```python
import os
import uuid
from fastapi import Depends, HTTPException
from runcycles import DecisionRequest, Subject, Action, Amount, Unit

def get_customer_id(user=Depends(get_current_user)) -> str:
    # get_current_user is your authentication dependency.
    # Replace with your own user -> customer account mapping.
    if user.customer_id is None or user.customer_id == "":
        # Never fall back to the tenant-wide budget for an unmapped user.
        raise HTTPException(status_code=403, detail="no customer account")
    return str(user.customer_id)  # e.g. a UUID column

async def budget_preflight(
    request: Request,
    customer_id: str = Depends(get_customer_id),
) -> None:
    client = request.app.state.cycles_client

    response = await client.decide(DecisionRequest(
        idempotency_key=str(uuid.uuid4()),
        subject=Subject(
            tenant=os.environ["CYCLES_TENANT"],
            workspace=customer_id,
        ),
        action=Action(kind="llm.completion", name="gpt-4o"),
        # Same estimate as guarded_llm_call below (default max_tokens=256)
        estimate=Amount(unit=Unit.USD_MICROCENTS, amount=256_000),
    ))

    if response.is_success:
        decision = response.get_body_attribute("decision")
        if decision == "DENY":
            raise HTTPException(status_code=402, detail="budget_exceeded")
```

Add it to the routes that do expensive work, for example `@app.get("/chat", dependencies=[Depends(budget_preflight)])`. FastAPI caches a dependency within one request, so `get_customer_id` runs once even when the route also asks for it. Give the preflight the same subject and action as the guarded call and a similar estimate, so both check the same budgets; if you set other subject defaults such as `CYCLES_APP`, add them to the preflight subject too. The preflight is advisory: the reservation that follows is what enforces the budget, and it can still deny. A `decide()` call that fails (for example a network error) is not a `DENY`, so this check lets the request through; raise an error instead if you prefer to fail closed.

## Per-customer budgets

Each API key belongs to one Cycles tenant, and the server rejects a subject whose `tenant` differs from the key's with 403 `FORBIDDEN`. With one app-wide key (`CYCLES_API_KEY`), keep `tenant` at your `CYCLES_TENANT` and put each end customer in a lower subject field such as `workspace`. Take the customer ID from the authenticated user or session, never from a request header the caller controls: a caller could otherwise spend another customer's budget. Subject fields on `@cycles` accept callables (runcycles 0.4.0+) that are invoked with the decorated function's arguments at reservation time:

```python
from fastapi import Depends
from runcycles import cycles, get_cycles_context, CyclesMetrics

# get_customer_id and budget_preflight are defined in Preflight dependency above.

@cycles(
    estimate=lambda prompt, **kw: kw.get("max_tokens", 256) * 1_000,
    actual=lambda result: result.get("cost", 0),
    action_kind="llm.completion",
    action_name="gpt-4o",
    unit="USD_MICROCENTS",
    # tenant is not set here, so it comes from the client config (CYCLES_TENANT).
    workspace=lambda prompt, customer_id: customer_id,
)
async def guarded_llm_call(prompt: str, customer_id: str) -> dict:
    ...

@app.get("/chat", dependencies=[Depends(budget_preflight)])
async def chat(prompt: str, customer_id: str = Depends(get_customer_id)):
    result = await guarded_llm_call(prompt, customer_id=customer_id)
    return {"response": result["content"]}
```

Create a budget for each customer at `tenant:<your tenant>/workspace:<customer_id>` (see [Budget Allocation and Management](/how-to/budget-allocation-and-management-in-cycles)). Scopes without a budget are skipped, so without one the customer's calls are limited only by the budgets that do exist on their path, such as the tenant-wide budget. Use stable customer IDs of at most 128 letters, digits, `.`, `_` or `-` that start and end with a letter or digit (the admin server rejects other budget scopes) and stay unique after lowercasing: the server lowercases scope values, so `TeamA` and `teama` would share one budget. UUIDs meet all of these.

If each customer needs its own Cycles tenant (separate API keys, balances and admin access), use one API key per tenant and pick the client from the authenticated customer; see [Building a Multi-Tenant AI SaaS](/how-to/multi-tenant-saas-with-cycles).

If you need control beyond what the decorator offers (custom reservation lifecycles, streaming), drop down to the programmatic client — see [Handling Streaming Responses](/how-to/handling-streaming-responses-with-cycles).

## Budget dashboard endpoint

Expose the signed-in customer's budget:

```python
import os
from fastapi import HTTPException

@app.get("/budget")
async def get_budget(request: Request, customer_id: str = Depends(get_customer_id)):
    client = request.app.state.cycles_client
    response = await client.get_balances(
        tenant=os.environ["CYCLES_TENANT"],
        workspace=customer_id,
    )
    if not response.is_success:
        raise HTTPException(status_code=500, detail=response.error_message)
    return response.body
```

## Key points

- **Use `AsyncCyclesClient`** in FastAPI — it shares the same async event loop.
- **Manage lifecycle with lifespan** — create the client on startup, close on shutdown.
- **Map HTTP errors** — `BudgetExceededError` → 402, retryable errors → 429.
- **Preflight with `decide()`** — lightweight budget check before expensive work.
- **Budget per customer** — keep `tenant` at the API key's tenant and put the authenticated customer in `workspace`; never trust a tenant or customer ID from a request header.
- **Set a default client** — avoids passing `client=` to every `@cycles` decorator.

## Full example

See [`examples/fastapi_integration.py`](https://github.com/runcycles/cycles-client-python/blob/main/examples/fastapi_integration.py) for a complete, runnable server. It is a single-tenant demo that reads the tenant from a request header; in production, derive the customer from authentication as shown above.

## Next steps

- [Error Handling Patterns in Python](/how-to/error-handling-patterns-in-python) — handling budget errors in Python
- [Handling Streaming Responses](/how-to/handling-streaming-responses-with-cycles) — budget-managed streaming
- [Testing with Cycles](/how-to/testing-with-cycles) — testing budget-guarded code
- [Production Operations Guide](/how-to/production-operations-guide) — running Cycles in production
- [FastAPI example (Python)](https://github.com/runcycles/cycles-client-python/blob/main/examples/fastapi_integration.py) — runnable FastAPI integration
