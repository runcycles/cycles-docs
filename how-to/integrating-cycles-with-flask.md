---
title: "Integrating Cycles with Flask"
description: "Add budget management to a Flask application using error handlers, per-customer budgets, and preflight budget checks with Cycles."
---

# Integrating Cycles with Flask

This guide shows how to add budget management to a Flask application using error handlers, per-customer budgets, and preflight budget checks.

## Prerequisites

```bash
pip install runcycles flask flask-login  # Flask-Login for the authentication example
```

```bash
export CYCLES_BASE_URL="http://localhost:7878"
export CYCLES_API_KEY="your-api-key"   # create via Admin Server — see note below
export CYCLES_TENANT="acme"
```

> **Need an API key?** Create one via the Admin Server — see [Deploy the Full Stack](/quickstart/deploying-the-full-cycles-stack#step-3-create-an-api-key) or [API Key Management](/how-to/api-key-management-in-cycles).

## Client initialization

Create a Cycles client at app startup:

```python
from flask import Flask
from runcycles import CyclesClient, CyclesConfig, set_default_client

app = Flask(__name__)

client = CyclesClient(CyclesConfig.from_env())
set_default_client(client)
app.config["CYCLES_CLIENT"] = client
```

Setting the default client means `@cycles`-decorated functions work without passing `client=` explicitly.

## Error handlers

Convert Cycles exceptions into appropriate HTTP responses:

```python
from flask import jsonify
from runcycles import BudgetExceededError, CyclesProtocolError

@app.errorhandler(BudgetExceededError)
def handle_budget_exceeded(exc):
    return jsonify({
        "error": "budget_exceeded",
        "message": "Insufficient budget for this request.",
        "retry_after_ms": exc.retry_after_ms,
    }), 402

@app.errorhandler(CyclesProtocolError)
def handle_protocol_error(exc):
    status = 429 if exc.is_retryable() else 503
    return jsonify({
        "error": str(exc.error_code),
        "message": str(exc),
        "retry_after_ms": exc.retry_after_ms,
    }), status
```

## Budget-guarded routes

Use the `@cycles` decorator on route handler functions or helper functions:

```python
from flask import request, jsonify
from runcycles import cycles, get_cycles_context, CyclesMetrics

PRICE_PER_INPUT_TOKEN = 250
PRICE_PER_OUTPUT_TOKEN = 1_000

@cycles(
    estimate=lambda prompt, **kw: len(prompt.split()) * 2 * PRICE_PER_INPUT_TOKEN
        + kw.get("max_tokens", 1024) * PRICE_PER_OUTPUT_TOKEN,
    actual=lambda result: result["cost"],
    action_kind="llm.completion",
    action_name="gpt-4o",
    unit="USD_MICROCENTS",
    # Subject fields accept callables (runcycles 0.4.0+), resolved from the
    # call's arguments before the reservation is created. tenant is not set
    # here, so it comes from the client config (CYCLES_TENANT).
    workspace=lambda prompt, **kw: kw["customer_id"],
)
def guarded_llm_call(prompt: str, max_tokens: int = 1024, *, customer_id: str) -> dict:
    ctx = get_cycles_context()
    if ctx and ctx.has_caps() and ctx.caps.max_tokens:
        max_tokens = min(max_tokens, ctx.caps.max_tokens)

    # Your LLM call here
    response = call_llm(prompt, max_tokens=max_tokens)

    if ctx:
        ctx.metrics = CyclesMetrics(
            tokens_input=response["usage"]["input_tokens"],
            tokens_output=response["usage"]["output_tokens"],
        )

    return {
        "content": response["content"],
        "cost": (response["usage"]["input_tokens"] * PRICE_PER_INPUT_TOKEN
                 + response["usage"]["output_tokens"] * PRICE_PER_OUTPUT_TOKEN),
    }

@app.route("/chat", methods=["POST"])
def chat():
    body = request.get_json()
    # get_customer_id is defined in Per-customer budgets below
    result = guarded_llm_call(body["prompt"], customer_id=get_customer_id())
    return jsonify({"response": result["content"]})
```

## Preflight budget check

Use `client.decide()` with a `before_request` hook to check budget before processing expensive requests:

```python
import os
import uuid
from flask import request, jsonify, g
from runcycles import DecisionRequest, Subject, Action, Amount, Unit

BUDGET_GUARDED_PATHS = {"/chat", "/summarize"}

@app.before_request
def budget_preflight():
    if request.path not in BUDGET_GUARDED_PATHS:
        return None

    g.customer_id = get_customer_id()  # see Per-customer budgets below

    response = client.decide(DecisionRequest(
        idempotency_key=str(uuid.uuid4()),
        subject=Subject(
            tenant=os.environ["CYCLES_TENANT"],
            workspace=g.customer_id,
        ),
        action=Action(kind="llm.completion", name="gpt-4o"),
        # Close to guarded_llm_call's estimate for a typical prompt
        estimate=Amount(unit=Unit.USD_MICROCENTS, amount=1_100_000),
    ))

    if response.is_success:
        decision = response.get_body_attribute("decision")
        if decision == "DENY":
            return jsonify({"error": "budget_exceeded"}), 402

    return None
```

Give the preflight the same subject and action as the guarded call and a similar estimate, so both check the same budgets; if you set other subject defaults such as `CYCLES_APP`, add them to the preflight subject too. The preflight is advisory: the reservation that follows is what enforces the budget, and it can still deny. A `decide()` call that fails (for example a network error) is not a `DENY`, so this hook lets the request through. Return an error instead if you prefer to fail closed.

## Per-customer budgets

Each API key belongs to one Cycles tenant, and the server rejects a subject whose `tenant` differs from the key's with 403 `FORBIDDEN`. With one app-wide key (`CYCLES_API_KEY`), keep `tenant` at your `CYCLES_TENANT` and put each end customer in a lower subject field such as `workspace`. Take the customer ID from the authenticated user or session, never from a request header the caller controls: a caller could otherwise spend another customer's budget. The `workspace=lambda ...` callable on the `guarded_llm_call` decorator above (runcycles 0.4.0+) reads the `customer_id` keyword argument on each call. The `/chat` route and the preflight hook both get it from one helper:

```python
from flask import abort, g
# Assumes Flask-Login is already set up on this app (a LoginManager with a
# user_loader), or substitute your own authentication.
from flask_login import current_user

def get_customer_id() -> str:
    if not current_user.is_authenticated:
        abort(401)
    # Replace with your own user -> customer account mapping.
    customer_id = current_user.customer_id
    if customer_id is None or customer_id == "":
        # Never fall back to the tenant-wide budget for an unmapped user.
        abort(403)
    return str(customer_id)  # e.g. a UUID column
```

Create a budget for each customer at `tenant:<your tenant>/workspace:<customer_id>` (see [Budget Allocation and Management](/how-to/budget-allocation-and-management-in-cycles)). Scopes without a budget are skipped, so without one the customer's calls are limited only by the budgets that do exist on their path, such as the tenant-wide budget. Use stable customer IDs of at most 128 letters, digits, `.`, `_` or `-` that start and end with a letter or digit (the admin server rejects other budget scopes) and stay unique after lowercasing: the server lowercases scope values, so `TeamA` and `teama` would share one budget. UUIDs meet all of these.

If each customer needs its own Cycles tenant (separate API keys, balances and admin access), use one API key per tenant and pick the client from the authenticated customer; see [Building a Multi-Tenant AI SaaS](/how-to/multi-tenant-saas-with-cycles).

## Budget dashboard endpoint

Expose the signed-in customer's budget:

```python
@app.route("/budget")
def get_budget():
    response = client.get_balances(
        tenant=os.environ["CYCLES_TENANT"],
        workspace=get_customer_id(),
    )
    if not response.is_success:
        return jsonify({"error": response.error_message}), 500
    return jsonify(response.body)
```

## Key points

- **Use `CyclesClient` (sync)** in Flask — Flask views are synchronous.
- **Initialize at app startup** — create the client once, store in `app.config`.
- **Map HTTP errors** — `BudgetExceededError` → 402, retryable errors → 429.
- **Preflight with `before_request`** — lightweight budget check before expensive work.
- **Budget per customer** — keep `tenant` at the API key's tenant and put the authenticated customer in `workspace`; never trust a tenant or customer ID from a request header.
- **Set a default client** — avoids passing `client=` to every `@cycles` decorator.

## Next steps

- [Integrating with Django](/how-to/integrating-cycles-with-django) — Django web framework integration
- [Integrating with FastAPI](/how-to/integrating-cycles-with-fastapi) — async Python web framework integration
- [Error Handling Patterns in Python](/how-to/error-handling-patterns-in-python) — handling budget errors in Python
- [Testing with Cycles](/how-to/testing-with-cycles) — testing budget-guarded code
- [Production Operations Guide](/how-to/production-operations-guide) — running Cycles in production
