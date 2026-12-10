---
title: "Rust Error Handling for AI Agent Budget Failures"
description: "Idiomatic Rust patterns for Cycles budget errors in async AI agents — retries, RAII safety, graceful degradation, with_cycles, ReservationGuard, CyclesClient."
head:
  - - meta
    - name: keywords
      content: "rust error handling ai agent, rust async error handling, rust budget exceeded, rust llm retry, rust raii safety, runcycles error patterns"
---

# Rust Error Handling for AI Agent Budget Failures

When your Rust async AI agent hits a budget limit, runs out of tokens, or sees a transient network failure mid-reservation — what should it do? This guide covers idiomatic Rust patterns for handling Cycles errors in async applications: retries, RAII-driven cleanup, graceful degradation, and the `BUDGET_EXCEEDED` / `RESERVATION_EXPIRED` decision points. Patterns work with `with_cycles()`, `ReservationGuard`, and the programmatic `CyclesClient`.

::: tip Also available
See [Error Handling in Python](/how-to/error-handling-patterns-in-python) or [TypeScript](/how-to/error-handling-patterns-in-typescript) for equivalent patterns, or the [general Error Handling Patterns](/how-to/error-handling-patterns-in-cycles-client-code) for language-agnostic concepts.
:::

The samples assume `runcycles` 0.5.0 or later: they rely on `Error::SettlementFailed` to keep a commit failure after the work out of the `BudgetExceeded` fallback arms (0.4.x returned the commit error unwrapped; see [Handling DENY decisions](#handling-deny-decisions)), and on the `code` field on `Error::BudgetExceeded` from 0.4.0. and a client built with `CyclesClient::new(CyclesConfig::from_env()?)` with `CYCLES_TENANT` set: from 0.3.3, `with_cycles()` fills the subject from the client config. With 0.3.2 or earlier, add `.subject(...)` to each `WithCyclesConfig`.

## Error enum

The `runcycles` crate uses a single `Error` enum (not a trait-object hierarchy):

```
Error
├── Transport(reqwest::Error)        — network failure, timeout, DNS
├── Api { status, code, message, … } — server returned an error response
├── BudgetExceeded { code, message, … } — budget denial (HTTP 409 or a reserve DENY)
├── CommitPending { reservation_id, last_error } — settlement is durably queued
├── SettlementFailed { reservation_id, commit_error } — with_cycles() work ran, then the commit failed (0.5.0+)
├── CommitRecoveryFailed { … }       — expired-commit fallback failed; spend unconfirmed, reconcile
├── Deserialization(serde_json::Error) — response body parse failure
├── Config(String)                    — invalid client configuration
└── Validation(String)                — invalid request or response, or the with_cycles() closure failed
```

## Error methods

Every `Error` variant exposes convenience methods:

```rust
use runcycles::Error;

fn handle(err: &Error) {
    // true for Transport; Api with 429, 5xx or a retryable code; and a
    // BudgetExceeded only when it came from a 429 with a retry delay
    // (a 409 budget denial is never retryable, even with retry_after)
    err.is_retryable();
    // true for any BudgetExceeded, or Api with code BudgetExceeded
    err.is_budget_exceeded();
    // error_code() is OverdraftLimitExceeded / DebtOutstanding (0.4.0+)
    err.is_overdraft_limit_exceeded();
    err.is_debt_outstanding();
    // Option<Duration> — server-suggested delay
    err.retry_after();
    // Option<&str> — server-assigned request ID
    err.request_id();
    // Option<ErrorCode> — parsed error code
    err.error_code();
    // Option<&Error> — the commit error inside a SettlementFailed (0.5.0+)
    err.settlement_error();
}
```

## Handling DENY decisions

When a reservation is denied, `with_cycles()` returns `Err(Error::BudgetExceeded { .. })`. The guarded closure does not execute.

From 0.5.0, if the closure returned and the final commit then fails, `with_cycles()` returns `Error::SettlementFailed`, with the commit error inside (`settlement_error()`). The work has happened and been paid for, so don't retry or fall back. A `BudgetExceeded` from `with_cycles()` therefore always means the reservation was denied.

In 0.4.x, `with_cycles()` returned the commit error itself, so a commit rejected with `409 BUDGET_EXCEEDED` or `OVERDRAFT_LIMIT_EXCEEDED` looked like a denial. On those versions, set a flag in the closure (`let mut ran = false;` and `ran = true;` before its `async move`) and only fall back on `BudgetExceeded` when it is still `false`.

### Basic catch

```rust
use runcycles::{with_cycles, WithCyclesConfig, Error, models::Amount};

let config = WithCyclesConfig::new(Amount::tokens(1000))
    .action("llm.completion", "gpt-4o");

// with_cycles runs the closure only after the reservation succeeds
let result = with_cycles(&client, config, |ctx| async move {
    let response = call_llm(&prompt).await?;
    let actual = Amount::tokens(42);
    Ok((response, actual))
}).await;

match result {
    Ok(response) => println!("Success: {response}"),
    // Reservation denied: nothing ran
    Err(Error::BudgetExceeded { message, .. }) => {
        println!("Budget exceeded: {message}");
        // Fall back to cheaper model or cached response
    }
    // The work ran and was paid for; settling it failed (0.5.0+)
    Err(e @ Error::SettlementFailed { .. }) => return Err(e.into()),
    Err(e) => return Err(e.into()),
}
```

The closure receives a `GuardContext` (with `decision`, `caps`, `reservation_id`, `affected_scopes`) and must return `Result<(T, Amount), Box<dyn std::error::Error + Send + Sync>>` (note: not `runcycles::Error`) — the value plus the actual cost for commit.

### With retry delay

The server may include a suggested retry delay:

```rust
match result {
    Err(Error::BudgetExceeded { retry_after: Some(delay), .. }) => {
        println!("Budget exceeded. Retrying in {delay:?}");
        tokio::time::sleep(delay).await;
        // Retry the operation
    }
    Err(Error::BudgetExceeded { .. }) => {
        // No retry hint — degrade immediately
        fallback_response()
    }
    _ => { /* ... */ }
}
```

### Degradation pattern

```rust
// Borrow so both closures below can use the prompt
let prompt = prompt.as_str();
let premium = WithCyclesConfig::new(Amount::tokens(2000))
    .action("llm.completion", "gpt-4o");

// with_cycles runs the closure only after the reservation succeeds
let result = with_cycles(&client, premium, |_ctx| async move {
    let r = call_llm_gpt4o(prompt).await?;
    Ok((r, Amount::tokens(1800)))
}).await;

let response = match result {
    Ok(r) => r,
    // Reservation denied: the premium call never ran, so try the cheaper model
    Err(Error::BudgetExceeded { .. }) => {
        // Try cheaper model with lower estimate
        let budget = WithCyclesConfig::new(Amount::tokens(500))
            .action("llm.completion", "gpt-4o-mini");
        with_cycles(&client, budget, |_ctx| async move {
            let r = call_llm_gpt4o_mini(prompt).await?;
            Ok((r, Amount::tokens(300)))
        }).await?
    }
    // Includes SettlementFailed: the premium call already ran and its
    // spend needs reconciling, so don't pay again
    Err(e) => return Err(e.into()),
};
```

## ReservationGuard RAII safety

The `ReservationGuard` provides compile-time and runtime safety that Python and TypeScript cannot:

### Compile-time: no double-commit

`commit()` and `release()` take `self` by value, consuming the guard. You cannot call either twice:

```rust
let guard = client.reserve(request).await?;

guard.commit(commit_req).await?;
// guard.commit(another_req).await?;  // ← Compile error: use of moved value
```

### Runtime: auto-release on drop

If a guard is dropped without `commit()` or `release()` (panic, early `?` return, scope exit), it attempts a best-effort release:

```rust
async fn process(client: &CyclesClient) -> Result<String, Error> {
    let guard = client.reserve(request).await?;

    let result = do_work().await?;  // ← If this fails, guard is dropped

    // Guard auto-releases via Drop — budget returns to pool
    // No leaked reservation, no manual cleanup needed

    guard.commit(commit_req).await?;
    Ok(result)
}
```

### Inspecting caps before execution

```rust
let guard = client.reserve(request).await?;

if guard.is_capped() {
    if let Some(caps) = guard.caps() {
        if let Some(max_tokens) = caps.max_tokens {
            // Reduce output length
            prompt_config.max_tokens = max_tokens as usize;
        }
        // Applies tool_allowlist (which takes precedence) and tool_denylist
        available_tools.retain(|t| caps.is_tool_allowed(&t.name));
    }
}

let result = execute_with_config(&prompt_config).await?;
guard.commit(commit_req).await?;
```

## Handling API errors

`Error::Api` covers all non-budget server errors:

`ReservationGuard::commit()` handles an expired commit itself: it switches the durable record to event mode and calls `POST /v1/events`. The HTTP 410 arm below therefore applies to low-level client calls, where the application owns persistence and event construction.

```rust
use runcycles::{models::ErrorCode, Error};

match result {
    Err(Error::Api { status, code, message, request_id, .. }) => {
        match status {
            409 => {
                // Note: the client converts 409s carrying BUDGET_EXCEEDED,
                // DEBT_OUTSTANDING, or OVERDRAFT_LIMIT_EXCEEDED into
                // Error::BudgetExceeded before they reach this arm — see
                // "Handling budget denials" above. Only non-budget 409s
                // (e.g. RESERVATION_FINALIZED) arrive as Error::Api.
                match code {
                    Some(ErrorCode::ReservationFinalized) => {
                        // COMMITTED or RELEASED. If it was released after
                        // the work ran, the spend is not recorded: check
                        // client.get_reservation() and, for RELEASED, record
                        // the known actual with create_event(), using one
                        // persisted idempotency key per settlement (a
                        // RELEASED reservation stays RELEASED after the
                        // event, so a fresh key on a retry charges twice).
                        // Keys last 7 days; after that, check the ledger
                        // before retrying
                        tracing::warn!("Reservation already finalized — check its status");
                    }
                    _ => tracing::error!("API error 409: {message}"),
                }
            }
            410 => {
                // Only a commit_reservation() after the work ran has spend
                // to recover: record the known actual as an event that
                // reuses the commit's idempotency key. A 410 from release
                // or extend needs no event. Events deduplicate for 7 days
                // (the expired reservation lasts longer): after that, check
                // the ledger before posting, or a lost response charges twice.
                if commit_after_work {
                    tracing::warn!("Reservation expired. Recording as event.");
                    record_as_event(&client, &commit_idempotency_key, actual_cost).await?;
                }
            }
            400 => {
                // Invalid request — do not retry
                tracing::error!("Invalid request: {message}");
            }
            500.. => {
                // Server error — retry
                tracing::error!(
                    request_id = request_id.as_deref().unwrap_or("unknown"),
                    "Server error {status}: {message}"
                );
            }
            _ => tracing::error!("Unexpected status {status}: {message}"),
        }
    }
    _ => { /* ... */ }
}
```

## Handling transport errors

Network failures, timeouts, DNS resolution:

```rust
match result {
    Err(Error::Transport(ref reqwest_err)) => {
        if reqwest_err.is_timeout() {
            tracing::warn!("Cycles request timed out — retrying");
        } else if reqwest_err.is_connect() {
            tracing::error!("Cannot reach Cycles server — check network");
        } else {
            tracing::error!("Transport error: {reqwest_err}");
        }
        // Retryable before the work runs. After it ran, retry only the
        // settlement with its original idempotency key, never the work
        // (for an event, within 7 days; after that, check the ledger).
    }
    _ => { /* ... */ }
}
```

## Catching all Cycles errors

```rust
use runcycles::{with_cycles, WithCyclesConfig, Error, models::{Amount, ErrorCode}};

let config = WithCyclesConfig::new(Amount::tokens(1000))
    .action("llm.completion", "gpt-4o");

let result = with_cycles(&client, config, |ctx| async move {
    let value = do_work().await?;
    Ok((value, Amount::tokens(800)))
}).await;

match result {
    Ok(value) => Ok(value),

    // The work ran, then settling it failed (0.5.0+). Don't fall back or
    // rerun the work: that pays twice. Only an inner CommitPending means
    // the SDK kept the settlement for replay; anything else needs
    // reconciling.
    Err(Error::SettlementFailed { reservation_id, commit_error }) => {
        tracing::error!("Settlement of {reservation_id} failed after the work ran: {commit_error}");
        Err(Error::SettlementFailed { reservation_id, commit_error })
    }

    // An invalid request, or the closure failed — possibly after paid work
    // (for example a response that didn't parse). Don't retry blindly.
    Err(e @ Error::Validation(_)) => {
        tracing::error!("Invalid request or closure failure: {e}");
        Err(e)
    }

    // Outstanding debt won't clear by waiting: surface it (0.4.0+)
    Err(e @ Error::BudgetExceeded { code: ErrorCode::DebtOutstanding, .. }) => {
        tracing::error!("Scope has outstanding debt: {e}");
        Err(e)
    }

    // Reservation denied — degrade. Any remaining DENY reaches this arm, including
    // policy denials such as ACTION_KIND_DENIED (code is BudgetExceeded)
    Err(Error::BudgetExceeded { code, message, .. }) => {
        tracing::info!("Budget denied ({code:?}): {message}");
        Ok(fallback_value())
    }

    // Below here the work never started: retrying won't redo it. A lost
    // reserve response can leave a hold on the server until it expires.

    // Server/protocol error — check retryability
    Err(e @ Error::Api { .. }) if e.is_retryable() => {
        tracing::warn!("Retryable API error: {e}");
        Err(e)
    }

    // Network failure — retry
    Err(e @ Error::Transport(_)) => {
        tracing::warn!("Transport error: {e}");
        Err(e)
    }

    // Non-retryable — fail
    Err(e) => {
        tracing::error!("Non-retryable error: {e}");
        Err(e)
    }
}
```

## Axum error handler

For Axum web applications, convert Cycles errors to HTTP responses:

```rust
use axum::response::{IntoResponse, Response};
use axum::http::StatusCode;
use axum::Json;
use runcycles::Error;
use serde_json::json;

impl IntoResponse for AppError {
    fn into_response(self) -> Response {
        match &self.error {
            // A denied reservation: the work never ran, so the client can
            // safely retry later
            Error::BudgetExceeded { retry_after, .. } => {
                let retry_secs = retry_after
                    .map(|d| d.as_secs().to_string())
                    .unwrap_or_else(|| "60".to_string());

                (
                    StatusCode::TOO_MANY_REQUESTS,
                    [("Retry-After", retry_secs)],
                    Json(json!({"error": "budget_exceeded", "message": "Budget limit reached."})),
                ).into_response()
            }

            // Debt and overdraft denials also arrive as Error::BudgetExceeded
            // and are handled by the arm above; match on its `code` field
            // (0.4.0+) to answer them differently. SettlementFailed (the work
            // ran, then the commit failed) falls through to here: don't
            // invite a retry.
            // Remaining errors:
            _ => {
                (
                    StatusCode::INTERNAL_SERVER_ERROR,
                    Json(json!({"error": "internal_error", "message": "An unexpected error occurred."})),
                ).into_response()
            }
        }
    }
}

// Build only from with_cycles() errors on runcycles 0.5.0+. A direct
// ReservationGuard::commit() can return BudgetExceeded after paid work, and so
// can with_cycles() on 0.4.x; neither should become a 429 inviting a retry.
struct AppError {
    error: Error,
}
```

## Transient vs non-transient errors

| Error | Retryable? | Action |
|---|---|---|
| `BudgetExceeded` (409) on a denied reservation | No (`is_retryable()` is `false`) | Budget may free up later. Treat `retry_after` as a hint for your own retry schedule, or degrade. |
| `SettlementFailed` (0.5.0+) | No (`is_retryable()` is `false`) | The `with_cycles()` work ran, then the commit failed. Don't retry or fall back: the work was paid for. If `settlement_error()` is `CommitPending`, the SDK queued it. For a commit rejection such as `409 BUDGET_EXCEEDED` (not a denial, despite the variant), reconcile `reservation_id`. For other errors, follow that error's settlement guidance below. In 0.4.x the commit error arrived unwrapped, so a commit-time `409 BUDGET_EXCEEDED` looked like a denial. |
| `BudgetExceeded` with `code` `DebtOutstanding` (409 `DEBT_OUTSTANDING`) | Wait | Requires an operator to repay the debt. Before 0.4.0, `code` didn't exist and `error_code()` reported `BudgetExceeded`; only the message told them apart. |
| `BudgetExceeded` with `code` `OverdraftLimitExceeded` (409 `OVERDRAFT_LIMIT_EXCEEDED`) | Wait | Requires operator intervention. Same pre-0.4.0 caveat. |
| `CommitPending` | Replay queued | Do not compensate with a new key; drain or allow startup replay. Replay posts with the original key; for a record in event mode, an event older than the 7-day event idempotency window can charge twice if the first attempt applied, so check the ledger before replaying old records. |
| `Api` with `ReservationExpired` (410) | No | Guard commit recovers automatically. A low-level commit that fails this way after billable work: record the known spend as an event with the commit's idempotency key (within the 7-day event idempotency window; after that, check the ledger first). A 410 from release or extend needs no event. |
| `Api` with `ReservationFinalized` (409) | No | Committed or released. Check `get_reservation()`; if it was released after the work ran, record the spend with `create_event()` under one persisted idempotency key reused on every attempt (within the 7-day event idempotency window; after that, check the ledger first). |
| `Api` with 5xx | Yes, before the work ran | Retry with exponential backoff. After the work ran, don't rerun it. Unless the error came wrapped in `CommitPending`, nothing is queued for replay: retry the settlement with its original request and key, or reconcile. Stop retrying and reconcile if same-key retries keep failing (an event's original response may be unrecoverable) or the 7-day event idempotency window has passed. |
| `Transport` | Yes, before the work ran | Same as 5xx. With journaling off, a lost commit response after the work ran surfaces as this error (inside `SettlementFailed` from `with_cycles()` 0.5.0+): reconcile. |
| `CommitRecoveryFailed` | No | The expired-commit fallback event failed and no durable record remains. The spend is unconfirmed (the event may have applied with its response lost): check the ledger, or retry the event with its original idempotency key within the server's 7-day event idempotency window; after that, check the ledger first. A fresh key can charge twice. |
| `Deserialization` | No | Usually a bug — report. From a commit or event it can also mean the response was cut off after the server applied it: retry the settlement with its original key (for an event, within the 7-day event idempotency window), or reconcile. |
| `Config` | No | Fix configuration before startup. |
| `Validation` | No | Invalid request: fix the parameters. It also covers a malformed server response, such as an `ALLOW` without `reservation_id`: inspect the response. From `with_cycles()` it can also mean the closure returned an error after starting. `with_cycles()` then attempts a best-effort release (if that fails, the hold lasts until it expires), so check whether provider work was billed. |

Use `error.is_retryable()` to check programmatically.

## Rust-specific advantages

| Feature | Rust | Python / TypeScript |
|---|---|---|
| Double-commit prevention | **Compile-time** (guard consumed by value) | Runtime exception |
| Auto-release on failure | **RAII Drop** (works on panic, `?`, scope exit) | `try/finally` or `async with` |
| Error exhaustiveness | **`match` requires all variants** | Catch-all or unhandled |
| Retryability check | `error.is_retryable()` built-in | `error.is_retryable()` |
| Heartbeat | Automatic via `tokio::spawn` | Automatic via background task |

## Error handling checklist

1. **Always match on `Error::BudgetExceeded`** at the boundary where user-facing behavior is determined
2. **Use `guard.is_capped()`** to inspect ALLOW_WITH_CAPS decisions before executing
3. **Let RAII handle cleanup** — don't manually release in every error path; the `Drop` impl does it
4. **Check `error.is_retryable()`** before implementing retry logic
5. **Check `error.retry_after()`** before choosing your own delay
6. **Log `error.request_id()`** for debugging server-side issues
7. **Treat `Error::CommitPending` as queued, not rejected** — never compensate with a different key
8. **Handle low-level reservation expiry** by durably recording known usage as a same-key event; guarded commit does this automatically
9. **Implement `IntoResponse`** in web frameworks for consistent API error responses

## Next steps

- [Getting Started with the Rust Client](/quickstart/getting-started-with-the-rust-client) — `with_cycles()`, `ReservationGuard`, and `CyclesClient` setup
- [Error Codes and Error Handling](/protocol/error-codes-and-error-handling-in-cycles) — protocol error code reference
- [Degradation Paths](/how-to/how-to-think-about-degradation-paths-in-cycles-deny-downgrade-disable-or-defer) — strategies for handling budget constraints
- [SDK Settlement Recovery and Durability](/protocol/sdk-settlement-recovery-and-durability) — journal, replay, expiry fallback, and guarantee boundary
- [How to Add Budget and Action Guardrails to Rust AI Agents](/blog/how-to-add-budget-and-action-guardrails-to-rust-ai-agents-with-cycles) — end-to-end Rust agent example
