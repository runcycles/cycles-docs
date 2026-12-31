---
title: "Upgrading Cycles Safely"
description: "Upgrade the Cycles service fleet and integrations safely with compatibility checks, rolling order, migration actions, verification, and rollback boundaries."
---

# Upgrading Cycles Safely

Cycles components release independently but share a protocol and Redis state. Treat an upgrade as a fleet change: identify behavior changes, protect Redis, upgrade consumers before producers, and validate one instance before broad rollout.

The [changelog](/changelog) is the current version and release-history authority. The YAML API specifications remain authoritative for wire behavior.

## Current target fleet

| Component | Current version | Compatibility target |
|---|---:|---|
| Runtime specification | `0.1.25.20` document revision | Protocol `v0.1.25` |
| Governance specification | `0.1.25.51` | Governance `v0.1.25` |
| Runtime server | `0.1.25.67` | Runtime specification `0.1.25.20` |
| Admin server | `0.1.25.66` | Governance specification `0.1.25.51` |
| Events service | `0.1.25.36` | Shared v0.1.25 Redis event, delivery, and evidence records |
| Dashboard | `0.1.25.94` | Current admin, runtime, and evidence views |

Client SDK and integration versions are listed in the [current version matrix](/changelog#current-versions). They can be upgraded independently unless their release notes require a newer server feature.

## Before the change window

1. Read every component's release notes between the deployed and target versions.
2. Search for `SECURITY`, `BEHAVIOR CHANGE`, `Migration`, new required environment variables, changed ports, and changed defaults.
3. Confirm the target versions in the [version compatibility table](/changelog#version-compatibility).
4. Run the target fleet against a copy of production-shaped Redis data.
5. Create and validate a complete Redis backup using the [backup and recovery runbook](/how-to/redis-backup-restore-disaster-recovery).
6. Record current image digests, configuration, secrets, Redis version, and queue depths.
7. Confirm rollback images are still available.

Do not use mutable `latest` tags. Pin a version or immutable digest for every service.

## Operator-action matrix

The table below consolidates current v0.1.25 changes that require deployment or client action. Purely additive/internal patches are omitted.

| When crossing | Required action |
|---|---|
| Runtime `<0.1.25.67` or admin `<0.1.25.66` → current | **The API reads and writes JSON only.** A request body sent as `application/yaml` gets `415 INVALID_REQUEST`. Response bodies under `/v1` are always `application/json`, whatever the `Accept` header asks for. Before upgrading, change clients that send YAML to send JSON with `Content-Type: application/json`; fields that the API does not know were ignored in YAML and get `400` in JSON. Clients that ask for YAML, or for a type such as `application/vnd.example+json`, must accept `application/json`. The Cycles clients and dashboard already do. Release notes: [runtime](https://github.com/runcycles/cycles-server/releases/tag/v0.1.25.67), [admin](https://github.com/runcycles/cycles-server-admin/releases/tag/v0.1.25.66) |
| Runtime `<0.1.25.66`, admin `<0.1.25.64` or events `<0.1.25.36` → current | **Upgrade soon: crafted JSON can use excessive CPU (CVE-2026-142547).** No API key is needed, because the public liveness and readiness probes on the runtime and admin servers, and the events management port `9980`, also parse a request body. Until you upgrade, block `/actuator` at your proxy and keep port `9980` private. The dashboard's production Compose stack does not forward `/actuator`, and its API routes reject requests without a valid key before reading their JSON. The Jackson update itself needs no configuration or migration change; check the rows below for any other version you cross. Release notes: [runtime](https://github.com/runcycles/cycles-server/releases/tag/v0.1.25.66), [admin](https://github.com/runcycles/cycles-server-admin/releases/tag/v0.1.25.64), [events](https://github.com/runcycles/cycles-server-events/releases/tag/v0.1.25.36) |
| Runtime `<0.1.25.64` → `>=0.1.25.64` | **API key `scope_filter` is enforced.** Keys with a filter get `403 FORBIDDEN` for subjects outside it, including settling existing out-of-filter reservations and replaying their idempotency keys; list and balance reads omit those rows. Review filters with `GET /v1/admin/api-keys` before upgrading; enforcement cannot be disabled. Entries match exactly and case-sensitively against the lowercase scope path, so an uppercase entry matches nothing. Scoped keys holding sorted reservation-list cursors must restart from the first page. **Overage policy now inherits:** a reservation or event that omits `overage_policy` follows the `commit_overage_policy` of the deepest budget in its unit that sets one, then the tenant default. Check budgets whose ancestors set `REJECT`. Clients that need a specific policy must send it; numeric values return `400`. The expired-commit fallback event sent by Python 0.5.0–0.5.3, TypeScript 0.4.0–0.4.3, Rust and Spring Boot starter 0.3.0–0.3.3, and Spring AI starter 0.4.0 omits the policy (earlier releases send no fallback event), so where `REJECT` is inherited and funds are short it now returns `409 BUDGET_EXCEEDED` and the spend is not recorded. Upgrade to Python 0.5.4, TypeScript 0.4.4, Rust 0.3.4, Spring Boot starter 0.3.4 or Spring AI starter 0.4.1, which send `ALLOW_IF_AVAILABLE` on new fallback events. Fallback events already journaled by an earlier release replay as stored, without the policy. |
| Admin `<0.1.25.63` → `>=0.1.25.63` | **Tenant webhooks apply the API key's `scope_filter`.** On `/v1/webhooks`, a filtered key gets `403 FORBIDDEN` for a subscription whose own `scope_filter` is missing or reaches beyond the key's filter, and the list leaves it out. Existing subscriptions keep delivering, so if tenants use filtered keys, list their subscriptions with the admin key and narrow or delete the ones that reach too far. See [Webhooks and scope-filtered keys](/how-to/managing-webhooks#webhooks-and-scope-filtered-keys). [Release notes](https://github.com/runcycles/cycles-server-admin/releases/tag/v0.1.25.63) |
| Admin `<0.1.25.62` → `>=0.1.25.62` | **`GET /v1/events` applies the API key's `scope_filter`.** A filtered key no longer sees events outside its filter, or events without a scope, including all `tenant.*` events. Give integrations that need those a key with an empty `scope_filter`. In a busy tenant, a filtered key that queries without `correlation_id` can get `400 LIMIT_EXCEEDED` when more than 5,000 events have to be checked for one page; use a smaller `limit` or a narrower `from`/`to`. [Release notes](https://github.com/runcycles/cycles-server-admin/releases/tag/v0.1.25.62) |
| Admin `<0.1.25.61` → `>=0.1.25.61` | **A bare `*` in an API key's `scope_filter` matches nothing.** Keys that relied on it get `403 FORBIDDEN` when they create, update or list policies with a scope pattern such as `tenant:acme/*`, list budgets or balances with such a `scope_prefix`, or look up or fund a budget with such a `scope`. Policy lists without a `scope_pattern` omit those policies. Review filters with `GET /v1/admin/api-keys` and use an entry that names a segment of the scope, such as `tenant:acme`, or an empty filter for a key that needs its whole tenant. [Release notes](https://github.com/runcycles/cycles-server-admin/releases/tag/v0.1.25.61) |
| Admin `<0.1.25.60` → `>=0.1.25.60` | API key `scope_filter` checks on budget and balance endpoints compare entries with the lowercase scope path, so an entry with uppercase letters matches no budget scope; rewrite such entries in lowercase. `scope_prefix` on budget and balance lists and the budget bulk-action filter matches the scope itself and its descendants only: `tenant:acme/workspace:eng` no longer matches `tenant:acme/workspace:engineering`, and a partial segment matches nothing. Review bulk-action filters and scripts that relied on string-prefix matching. For substring lookups use `search` on `GET /v1/admin/budgets` or the bulk-action filter; `GET /v1/balances` has no `search`. [Release notes](https://github.com/runcycles/cycles-server-admin/releases/tag/v0.1.25.60) |
| Events service `<0.1.25.33` → `>=0.1.25.33` | Before rollout, if your Redis ACL restricts commands per key, grant the worker `HEXISTS` on `dispatch:send:members` and `ZSCORE` on `dispatch:recovery:staged`. Upgrading does not wake tenant deliveries an earlier version already stranded (deliveries stay `PENDING` while a `dispatch:ordering:tenant:{tenant}` list persists and nothing is sent); run `tools/repair/readmit-stranded-tenant-head.lua` once per affected list after every worker is upgraded. [Release notes](https://github.com/runcycles/cycles-server-events/releases/tag/v0.1.25.33) |
| Events service `<0.1.25.32` → `>=0.1.25.32` | Verify the worker can run `EVAL` with every key the terminal scripts pass, `HGET` on the claim-owner hash, and the listed commands on each delivery, subscription, history and outbox key. A missing claim-owner permission stops finalization before any write. Redis 6 can retain partial writes after a permission denial. [Terminal delivery ACL checklist](https://github.com/runcycles/cycles-server-events/blob/v0.1.25.32/OPERATIONS.md#redis-acl-for-terminal-delivery-writes) |
| Events service `<0.1.25.31` → `>=0.1.25.31` | Stop senders running `0.1.25.30` or earlier before starting workers that persist retry checkpoints. Before rollback, let upgraded workers drain pending checkpoints with a writable retry queue. [Worker upgrade and rollback procedure](https://github.com/runcycles/cycles-server-events/blob/v0.1.25.32/OPERATIONS.md#upgrading-dispatch-workers) |
| Admin `<0.1.25.57` or events `<0.1.25.31` → current | Upgrade admin and events together. A host wildcard in `allowed_url_patterns` now stays inside the hostname, so a target that matched only because the wildcard reached into its path, query or user-info is rejected on create, on updates that supply `url`, and at delivery. Review patterns for targets with nested paths or query strings. [Admin release notes](https://github.com/runcycles/cycles-server-admin/releases/tag/v0.1.25.57) |
| Events service `<0.1.25.30` → `>=0.1.25.30` | Stop senders running `0.1.25.29` or earlier before starting workers that create terminal-response checkpoints. Before rollback, let upgraded workers finish pending checkpoints while subscription rows are healthy. [Worker upgrade and rollback procedure](https://github.com/runcycles/cycles-server-events/blob/v0.1.25.32/OPERATIONS.md#upgrading-dispatch-workers) |
| Events service `<0.1.25.28` → `>=0.1.25.28` | Stop all older workers before starting the new ones. If exact first-send order across the cutover matters, pause producers and let the old workers drain the pending, retry and processing queues first. Grant the worker's Redis ACL access to `dispatch:send:*`, `dispatch:sending*`, `dispatch:ordering:*` and `dispatch:recovery:staged`, plus the `EVALSHA`, `EVAL`, `ZPOPMAX`, `TYPE` and `RENAME` commands. Rolling back to `0.1.25.27` or earlier requires a full drain and removal of the ready-queue migration counter. [Worker upgrade procedure](https://github.com/runcycles/cycles-server-events/blob/v0.1.25.32/OPERATIONS.md#upgrading-dispatch-workers) · [Rollback procedure](https://github.com/runcycles/cycles-server-events/blob/v0.1.25.32/OPERATIONS.md#rolling-back-tenant-ordered-dispatch) |
| Events service `<0.1.25.27` → `>=0.1.25.27` | Stop all legacy dispatch workers before starting the new workers. To preserve per-tenant delivery order through the cutover, pause producers and drain legacy queues first. See the [worker upgrade and rollback procedure](https://github.com/runcycles/cycles-server-events/blob/v0.1.25.27/OPERATIONS.md#upgrading-dispatch-workers). |
| Events service `<0.1.25.9` → `>=0.1.25.9` | Move liveness, readiness, and Prometheus checks from application port `7980` to management port `9980`. Keep both ports internal. |
| Admin server `<0.1.25.24` → `>=0.1.25.24` | Callers that depend on list ordering must pass a supported `sort_by` and `sort_dir`; budget and webhook default ordering changed. |
| Admin server `<0.1.25.28` → `>=0.1.25.28` | Replace new audit queries for `<unauthenticated>` with `__unauth__` or `__admin__`. Historical rows remain queryable until retention expires. |
| Runtime `<0.1.25.60` → current | Runtime endpoints enforce API-key permissions. Check older keys for missing grants before upgrading, or set `cycles.auth.enforce-permissions=false` while you migrate them. Leave `cycles.decisions.emit-tenant-suspended-reason=false` until every replica supports `TENANT_SUSPENDED`. If you enabled it, disable it on every replica and wait 24 hours for cached responses to expire before rolling back. [Runtime release notes](https://github.com/runcycles/cycles-server/releases/tag/v0.1.25.60) |
| Runtime `<0.1.25.45` or admin `<0.1.25.45` → current | Add `X-Admin-API-Key` to aggregate actuator, Prometheus, OpenAPI, and Swagger requests. Liveness/readiness probes remain public. |
| Runtime `<0.1.25.46` → current | Account for default rate limiting on public evidence/JWKS endpoints and handle `429 LIMIT_EXCEEDED` plus `Retry-After`. |
| Runtime `<0.1.25.47` or admin `<0.1.25.35` → current | Expect closed-tenant mutation guards and cascade behavior. Fresh dry-run/decide evaluations deny with `TENANT_CLOSED`; persisting runtime mutations can return `409 TENANT_CLOSED`. |
| Admin `<0.1.25.49` → current | Rewrite webhook bare-prefix `scope_filter` values to the exact or trailing-`*` syntax. “Base plus descendants” needs two subscriptions. |
| Admin `<0.1.25.51` or events `<0.1.25.23` → current | Upgrade all events workers and admin instances to enforce the tenant/admin webhook category boundary across write, dispatch, retry, replay, and last-mile delivery. |
| Admin `<0.1.25.54` or events `<0.1.25.25` → current | Provide the same 32-byte `WEBHOOK_SECRET_ENCRYPTION_KEY`. Missing keys fail startup; plaintext requires the explicit development-only `WEBHOOK_SECRET_ALLOW_PLAINTEXT=true` escape hatch. |
| Events `<0.1.25.25` → current | Review webhook targets against the always-on SSRF baseline. Private, local, metadata, CGNAT, and IPv6 unique-local destinations are denied unless an explicit development policy permits them. |
| Dashboard `<0.1.25.64` → current production stack | Supply the required Redis password and webhook-secret encryption configuration used by the hardened Compose stack; update health checks to readiness endpoints. |

When release notes and this summary disagree, follow the release notes and YAML specifications.

## Rolling order

For the admin `0.1.25.56` cutover, upgrade every runtime producer to `0.1.25.61` and every events worker to `0.1.25.26` first. Once both are healthy, drain and stop all older admin writers, including replicas and scheduled jobs. Take a Redis snapshot before starting the new admin and let its startup migration encrypt existing webhook headers. Restore traffic after readiness. Older writers can erase encrypted headers. See the [release cutover and rollback instructions](https://github.com/runcycles/cycles-dashboard/blob/v0.1.25.87/OPERATIONS.md#upgrades-and-rollback).

For other additive v0.1.25 patches, upgrade components in this order:

1. **Events service** — it consumes event, delivery, and evidence records produced by the other services.
2. **Runtime and admin servers** — upgrade one instance at a time; either service can precede the other unless a release note names a paired security rollout.
3. **Dashboard** — upgrade after the APIs it calls.
4. **Client SDKs and integrations** — roll out after the server features they consume are available.

Consumer-before-producer reduces the chance that an older worker sees a record introduced by a newer producer. A release-specific order overrides this general sequence.

For paired security fixes, do not declare the rollout complete until every named component and replica is upgraded. For example, the tenant webhook category boundary requires admin `0.1.25.51+` and every events worker at `0.1.25.23+`.

## Upgrade each service

For each component:

1. Remove one instance from traffic or stop one worker.
2. Start the target image with the production configuration.
3. Wait for its readiness endpoint:

   | Service | Readiness |
   |---|---|
   | Runtime | `http://host:7878/actuator/health/readiness` |
   | Admin | `http://host:7979/actuator/health/readiness` |
   | Events | `http://host:9980/actuator/health/readiness` |

4. Inspect startup logs for configuration fallback, encryption, Redis, lease, queue, or schema warnings.
5. Run the component checks below.
6. Keep the instance under observation before replacing the next replica.

Do not run old and new events workers together longer than necessary when a release note says enforcement is per-worker. An old worker can continue processing shared queue items with its old behavior.

## Verification

### Runtime

- Read a representative balance.
- Create and release a small test reservation with a stable idempotency key.
- Repeat the request and verify idempotent replay.
- Verify expected `DENY` behavior against a constrained test scope.
- Check error and latency metrics.

### Admin

- List tenants, budgets, policies, API keys, webhooks, events, and audit records.
- Verify filters, sort order, and cursors used by operator automation.
- Use a test tenant for any mutation probe.
- Confirm operational endpoints require the expected admin header.

### Events

- Verify `dispatch:pending`, `dispatch:processing`, and `dispatch:retry` do not grow unexpectedly.
- Send a webhook test to an approved target.
- Confirm retry, ownership-boundary, SSRF, and auto-disable metrics remain healthy.
- If evidence is enabled, verify pending records become signed envelopes and the public JWKS resolves the signer.

### Dashboard

- Log in through the production reverse proxy.
- Load overview, tenants, budgets, reservations, webhooks, events, audit, and evidence views.
- Confirm the login/sidebar shows the target dashboard version and no backend API-shape errors appear.

## Rollback

Before rolling back:

1. stop the rollout and block new writes if state compatibility is uncertain;
2. read the release notes for storage migrations or one-way behavior changes;
3. preserve logs and the current Redis state;
4. roll back one instance in isolation and validate it against a copy of the current Redis dataset.

Current v0.1.x wire changes are designed to be additive, and the service processes are stateless. That does not make every behavior rollback invisible: a newer service may already have written records, changed webhook subscriptions, closed tenants, emitted events, or consumed queue items that an older service will not undo.

Do not restore Redis merely to roll back application binaries. A Redis restore is a data-loss operation relative to every write after the restore point and requires the full [disaster-recovery procedure](/how-to/redis-backup-restore-disaster-recovery).

## Post-upgrade record

Record:

- deployed versions and immutable image digests;
- start/end time and operator;
- migration actions completed;
- readiness and smoke-test results;
- queue-depth and error-rate comparison;
- rollback point and backup checksum;
- any deferred client or integration upgrades.

## Related

- [Changelog and Current Versions](/changelog)
- [Deploying the Full Cycles Stack](/quickstart/deploying-the-full-cycles-stack)
- [Production Operations](/how-to/production-operations-guide)
- [Redis Backup, Restore, and Disaster Recovery](/how-to/redis-backup-restore-disaster-recovery)
- [Server Configuration Reference](/configuration/server-configuration-reference-for-cycles)
