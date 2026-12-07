---
title: "Who Sets the Expiry on a Budget Event?"
date: 2026-12-09
author: Albert Mavashev
tags:
  - engineering
  - operations
  - reliability
  - redis
description: "A staging drill traces two Cycles budget events from their writers to Redis and shows how to verify event retention before and after a Docker Compose upgrade."
blog: true
sidebar: false
featured: false
head:
  - - meta
    - name: keywords
      content: budget event retention, Redis TTL, Docker Compose, Cycles runtime events, webhook delivery retention
---

# Who Sets the Expiry on a Budget Event?

I set event retention to 30 days, credited a test [tenant](/glossary#tenant)’s budget, then asked for a [reservation](/glossary#reservation) just above its available balance. Within seconds, the funding event had 30 days left in Redis. The denial had 90. Both records belonged to the same tenant in the same Redis database.

The difference was the process that wrote each record. In the [dashboard](/glossary#dashboard)’s production Compose bundle at v0.1.25.88, the [admin server](/glossary#admin-server) and events worker received the retention settings. The runtime server used its image defaults. The error was easy to miss because a deployment using the default of 90 days produced the expected result on both paths. [Compose fix and regression test](https://github.com/runcycles/cycles-dashboard/pull/429)

## Two writers set the event retention

A budget credit goes through the admin server. Its funding script writes the ledger change and the `budget.funded` event in one Redis operation. It stores the event with `SET … EX`, using the lifetime the admin server passed in seconds. A retry with the same funding [idempotency key](/glossary#idempotency-key) can replay the original response, so use a fresh key to generate a fresh observation. [Funding script](https://github.com/runcycles/cycles-server-admin/blob/v0.1.25.58/cycles-admin-service/cycles-admin-service-data/src/main/resources/redis/budget-fund.lua) · [How a budget top-up is recorded](/blog/agent-budget-top-up)

A live reservation request goes through the runtime server. In this drill, the request exceeded the available budget and returned HTTP 409 with `BUDGET_EXCEEDED`. The runtime wrote a `reservation.denied` event and issued `EXPIRE` using its own retention setting. Both writers also added the event ID to a sorted set for the tenant. The full event lives under a separate Redis key, `event:<event_id>`. [Runtime event writer](https://github.com/runcycles/cycles-server/blob/v0.1.25.62/cycles-protocol-service/cycles-protocol-service-data/src/main/java/io/runcycles/protocol/data/repository/EventEmitterRepository.java)

I measured each record’s remaining time to live (TTL) in an isolated deployment. I changed only the Compose bundle between runs, kept the Redis volume, and repeated the two requests using a fresh tenant. The v0.1.25.89 bundle passes both retention settings to the runtime. Both bundles pinned runtime 0.1.25.62, admin 0.1.25.58 and events 0.1.25.33. [Dashboard v0.1.25.89 release](https://github.com/runcycles/cycles-dashboard/pull/430)

| Records sampled | Funding event TTL | Reservation denial TTL |
| --- | ---: | ---: |
| Fresh writes with v0.1.25.88 | 2,591,997 s | 7,775,997 s |
| Fresh writes with v0.1.25.89 | 2,591,997 s | 2,591,997 s |
| Original v0.1.25.88 records, read again after upgrade | 2,591,962 s | 7,775,962 s |

Thirty days is 2,592,000 seconds. The original denial lost 35 seconds between readings and kept its original deadline. The first denial written by the reconfigured runtime took the 30-day setting immediately.

## Why an event can disappear from a list before it expires

Suppose an operator investigates that original denial on day 31. The events worker periodically trims old members from the tenant’s event index by timestamp. With a 30-day setting, a cleanup pass can remove the denial’s ID while the underlying record still has nearly two months to live. The runtime also sweeps these indexes on its own schedule. An empty search result alone tells the operator very little about when Redis will delete the record. This is a consequence of the cleanup code. The drill above measured fresh TTLs. [Worker index cleanup](https://github.com/runcycles/cycles-server-events/blob/v0.1.25.33/src/main/java/io/runcycles/events/service/RetentionCleanupService.java) · [Event and delivery retention](/blog/real-time-budget-alerts-for-ai-agents)

Keep the event ID when investigating a discrepancy. `ZSCORE events:<tenant_id> <event_id>` checks whether the tenant index still contains it. `TTL event:<event_id>` reports the seconds left on the record itself. A TTL of `-2` means the key is absent at the time of the check. A TTL of `-1` means the key exists with no expiry set. [Redis TTL](https://redis.io/docs/latest/commands/ttl/)

## Verify the retention policy on your deployment

**Check what Compose passes to each service.** In an isolated stack, set `EVENT_TTL_DAYS=30` and `DELIVERY_TTL_DAYS=7` in the environment used by the production Compose file. The first setting controls event records. The second controls [webhook delivery](/glossary#webhook-delivery) records, which have a separate default of 14 days. This command prints only the service names and those two settings. [Dashboard deployment guide](/quickstart/deploying-the-cycles-dashboard) · [Docker Compose config](https://docs.docker.com/reference/cli/docker/compose/config/)

```sh
docker compose -f docker-compose.prod.yml config --format json |
  jq -r '.services | to_entries[]
    | select(.key == "cycles-admin" or .key == "cycles-server" or .key == "cycles-events")
    | [.key, (.value.environment.EVENT_TTL_DAYS // "unset"),
             (.value.environment.DELIVERY_TTL_DAYS // "unset")] | @tsv'
```

**Generate both events.** Recreate the affected staging services with the new configuration. Follow the full-stack quickstart to create a test tenant, a tenant key and a budget. Its examples use separate localhost ports for the two APIs. With the production bundle, send API requests through the staging dashboard’s HTTPS origin, or publish the two backend ports on loopback in your isolated stack. I allocated 100 `USD_MICROCENTS`, credited 10 and requested 111 with a fresh reservation idempotency key. Use a live reservation with `overage_policy` set to `REJECT`. The budget credit and denial are enough for this check, even without a [webhook subscription](/glossary#webhook-subscription). [Full-stack quickstart](/quickstart/deploying-the-full-cycles-stack)

**Read the two expiry values.** Find the `budget.funded` and `reservation.denied` IDs for that tenant in the dashboard’s Events view, or read the recent IDs from the tenant index and inspect each event’s `event_type`. In an authenticated Redis CLI connected to the staging database, substitute those IDs below. [Server configuration reference](/configuration/server-configuration-reference-for-cycles)

```text
ZRANGE events:<tenant_id> -10 -1
GET event:<event_id>
TTL event:<funding_event_id>
TTL event:<denial_event_id>
```

If you are checking an upgrade, retain one denial ID from before the rollout. Read it alongside a newly generated denial afterward. The two readings tell you which policy new writes are receiving and how long a record written under the previous policy can still be present.

## Resources

- [Production Compose bundle at v0.1.25.89](https://github.com/runcycles/cycles-dashboard/blob/v0.1.25.89/docker-compose.prod.yml)
- [Governance API specification](https://github.com/runcycles/cycles-protocol/blob/0683a24/cycles-governance-admin-v0.1.25.yaml)
- [Redis EXPIRE](https://redis.io/docs/latest/commands/expire/)
