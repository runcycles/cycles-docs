---
title: "Who Sets the Expiry on a Budget Event?"
date: 2026-12-09
author: Albert Mavashev
tags:
  - engineering
  - operations
  - reliability
  - redis
description: "A 30-day retention setting gave one Cycles budget event 90 days in Redis. Reproduce the mismatch and verify how a Compose upgrade changes expiry on new writes."
blog: true
sidebar: false
featured: false
head:
  - - meta
    - name: keywords
      content: budget event retention, Redis TTL, Docker Compose, Cycles runtime events, webhook delivery retention
---

# Who Sets the Expiry on a Budget Event?

I set retention for [lifecycle events](/glossary#event-webhook) to 30 days, credited a test [tenant](/glossary#tenant)’s budget, then asked for a [reservation](/glossary#reservation) just above its available balance. Within seconds, the funding event had 30 days left in Redis. The denial had 90. Both records belonged to the same tenant in the same Redis database.

The difference was the process that wrote each record. In the [dashboard](/glossary#dashboard)’s production Compose bundle at v0.1.25.88, the [admin server](/glossary#admin-server) and [Events Service](/glossary#events-service) received the retention settings. The [runtime server](/glossary#cycles-server) used its built-in defaults. The error was easy to miss because a deployment using the default of 90 days produced the expected result on both paths. [Compose fix and regression test](https://github.com/runcycles/cycles-dashboard/pull/429)

## Two writers set the event retention

A budget credit goes through the admin server. Its funding script writes the ledger change and the `budget.funded` event in one Redis operation. It stores the event with `SET … EX`, using the lifetime the admin server passed in seconds. A retry with the same funding [idempotency key](/glossary#idempotency-key) can replay the original response, so use a fresh key to generate a fresh observation. [Funding script](https://github.com/runcycles/cycles-server-admin/blob/v0.1.25.58/cycles-admin-service/cycles-admin-service-data/src/main/resources/redis/budget-fund.lua) · [How a budget top-up is recorded](/blog/agent-budget-top-up)

A live reservation request goes through the runtime server. In this drill, the request exceeded the available budget and returned HTTP 409 with `BUDGET_EXCEEDED`. The runtime wrote a `reservation.denied` event and issued `EXPIRE` using its own retention setting. Both writers also added the event ID to a sorted set for the tenant. The full event lives under a separate Redis key, `event:<event_id>`. [Runtime event writer](https://github.com/runcycles/cycles-server/blob/v0.1.25.62/cycles-protocol-service/cycles-protocol-service-data/src/main/java/io/runcycles/protocol/data/repository/EventEmitterRepository.java)

## Redis TTLs before and after the upgrade

I measured each record’s remaining time to live (TTL) in an isolated deployment. Between runs, I kept the Redis volume and repeated the two requests with a fresh tenant. The v0.1.25.89 Compose file updates the dashboard image and passes both retention settings to the runtime. The backend images stayed at runtime 0.1.25.62, admin 0.1.25.58 and events 0.1.25.33. [Dashboard v0.1.25.89 release PR](https://github.com/runcycles/cycles-dashboard/pull/430)

| Records sampled | Funding event TTL | Reservation denial TTL |
| --- | ---: | ---: |
| Fresh writes with v0.1.25.88 | 2,591,997 s | 7,775,997 s |
| Fresh writes with v0.1.25.89 | 2,591,997 s | 2,591,997 s |
| Original v0.1.25.88 records, read again after upgrade | 2,591,962 s | 7,775,962 s |

Thirty days is 2,592,000 seconds. The original denial lost 35 seconds between readings and kept its original deadline. The first denial written by the reconfigured runtime took the 30-day setting immediately.

## Why an event can disappear from a list before it expires

The drill measured TTLs immediately. The cleanup code explains what an operator could see later, depending on the configured retention period.

- **30 days.** The Events Service trims the tenant’s index by timestamp. On day 31, a cleanup pass can remove the original denial’s ID from the index used to list that tenant’s events, while the record still has nearly two months left in Redis. [Admin event listing](https://github.com/runcycles/cycles-server-admin/blob/v0.1.25.58/cycles-admin-service/cycles-admin-service-data/src/main/java/io/runcycles/admin/data/repository/EventRepository.java) · [Worker index cleanup](https://github.com/runcycles/cycles-server-events/blob/v0.1.25.33/src/main/java/io/runcycles/events/service/RetentionCleanupService.java) · [Event and delivery retention](/blog/real-time-budget-alerts-for-ai-agents#retention-and-resource-management)
- **180 days.** If the v0.1.25.88 deployment stays in place, the runtime still gives its denial a 90-day expiry. Its own scheduled cleanup also trims the shared event indexes at 90 days. An admin-written funding event could then have about 90 days left on its key even after the runtime removes its ID from the index. [Runtime retention sweep](https://github.com/runcycles/cycles-server/blob/v0.1.25.62/cycles-protocol-service/cycles-protocol-service-data/src/main/java/io/runcycles/protocol/data/repository/EventEmitterRepository.java#L59-L74)

Keep the event ID when investigating a discrepancy. `ZSCORE events:<tenant_id> <event_id>` checks whether the tenant index still contains it. `TTL event:<event_id>` reports the seconds left on the record itself. A TTL of `-2` means the key is absent at the time of the check. A TTL of `-1` means the key exists with no expiry set. [Redis TTL](https://redis.io/docs/latest/commands/ttl/)

## Verify the retention policy on your deployment

**Check what Compose passes to each service.** Start with an isolated staging project configured as in the dashboard deployment guide. Use the v0.1.25.88 file as `docker-compose.prod.yml`. Set `EVENT_TTL_DAYS=30` and `DELIVERY_TTL_DAYS=7` in its `.env`. The second setting controls [webhook delivery](/glossary#webhook-delivery) records. On v0.1.25.88 the runtime would give a delivery it created its default of 14 days. The measurements above cover event records only. This command prints the service names and both settings. [v0.1.25.88 Compose file](https://github.com/runcycles/cycles-dashboard/blob/v0.1.25.88/docker-compose.prod.yml) · [Server configuration reference](/configuration/server-configuration-reference-for-cycles) · [Dashboard deployment guide](/quickstart/deploying-the-cycles-dashboard) · [Docker Compose config](https://docs.docker.com/reference/cli/docker/compose/config/)

```sh
docker compose -f docker-compose.prod.yml config --format json |
  jq -r '.services | to_entries[]
    | select(.key == "cycles-admin" or .key == "cycles-server" or .key == "cycles-events")
    | [.key, (.value.environment.EVENT_TTL_DAYS // "unset"),
             (.value.environment.DELIVERY_TTL_DAYS // "unset")] | @tsv'
```

On v0.1.25.88, the runtime row reads `unset` for both values. Start the staging stack with `docker compose -f docker-compose.prod.yml up -d --wait`.

**Generate both events.** Use the full-stack quickstart to create a tenant, tenant key and budget. For this production bundle, use your staging dashboard’s HTTPS origin for both API base URLs. I allocated 100 `USD_MICROCENTS`, credited 10 and requested 111 in a live reservation using a fresh idempotency key. The 111 estimate exceeds the 110 available. The two events are written even without a [webhook subscription](/glossary#webhook-subscription). [Full-stack quickstart](/quickstart/deploying-the-full-cycles-stack)

**Read the two expiry values.** Find the `budget.funded` and `reservation.denied` IDs for that tenant in the dashboard’s Events view, or read the recent IDs from the tenant index and inspect each event’s `event_type`. Open a Redis CLI inside the staging Redis container and substitute the IDs in the commands below.

```sh
docker compose -f docker-compose.prod.yml exec redis \
  sh -c 'REDISCLI_AUTH="$REDIS_PASSWORD" exec redis-cli'
```

```text
ZRANGE events:<tenant_id> -10 -1
GET event:<event_id>
TTL event:<funding_event_id>
TTL event:<denial_event_id>
```

**Repeat across the upgrade.** Save both event IDs and their TTLs. In the same project directory, replace `docker-compose.prod.yml` with the v0.1.25.89 file. Keep the project name, `.env` and Redis volume. Run the configuration check again. All three services should now show `30` and `7`. Run `docker compose -f docker-compose.prod.yml up -d --wait` again so Compose recreates the services whose configuration changed. [v0.1.25.89 Compose file](https://github.com/runcycles/cycles-dashboard/blob/v0.1.25.89/docker-compose.prod.yml)

Read the saved IDs, then repeat the credit and denial with a new tenant ID and fresh idempotency keys. Both new event TTLs should be close to 2,592,000 seconds. If 30 days is your deletion deadline, account separately for runtime records written before the fix. Those keys retain their original expiry. Any correction to historical records needs to use the original event timestamp when calculating the deadline.

## Resources

- [Production Compose bundle at v0.1.25.89](https://github.com/runcycles/cycles-dashboard/blob/v0.1.25.89/docker-compose.prod.yml)
- [Governance API specification](https://github.com/runcycles/cycles-protocol/blob/0683a24/cycles-governance-admin-v0.1.25.yaml)
- [Redis EXPIRE](https://redis.io/docs/latest/commands/expire/)
