---
title: "One Slow Webhook Receiver Stalled Every Tenant"
date: 2026-12-01
author: Albert Mavashev
tags:
  - engineering
  - webhooks
  - reliability
  - multi-tenant
  - operations
description: "One 500 ms webhook receiver pushed other tenants' delivery p95 to 51 s. How per-tenant queues fixed it, what concurrency broke, and a load test to rerun."
blog: true
sidebar: false
featured: false
head:
  - - meta
    - name: keywords
      content: webhook delivery, head-of-line blocking, per-tenant queues, Redis, multi-tenant webhooks, webhook ordering, load test
---

# One Slow Webhook Receiver Stalled Every Tenant

Eight [tenants](/glossary#tenant) share a Cycles [events service](/glossary#events-service) worker. Together they produce 20 webhook deliveries a second. Seven of their endpoints answer immediately. The eighth takes 500 ms to send its response headers. On events server 0.1.25.27, a minute of that traffic pushed the seven healthy tenants' p95, measured from enqueue until their receiver read the request, to about **51 seconds**. None of them had changed anything.

The per-tenant scheduler that shipped in 0.1.25.28 changed that. On 0.1.25.32, the same minute measured 8.3–8.6 ms. Four releases followed 0.1.25.28 within a day. Most of their work went into cases that concurrent sends created, not into the scheduler itself.

<!-- more -->

## One ordering lease for every webhook

The Cycles specs promise less than you might expect. A tenant's events are dispatched in order on their first attempt. A retried delivery can arrive after later events, and ordering across tenants is not guaranteed at all. A [webhook subscription](/glossary#webhook-subscription) that sees `budget.exhausted` before the `budget.threshold_crossed` that preceded it should reorder by the event's `timestamp`. [Runtime protocol: webhook delivery](https://github.com/runcycles/cycles-protocol/blob/main/cycles-protocol-v0.yaml) · [Webhook delivery contract](/blog/webhook-delivery-operators-can-trust)

Version 0.1.25.24 enforced first-attempt order across replicas with a stronger mechanism than that guarantee needed: a fleet-wide lease in Redis, `dispatch:ordering:lock`. A worker took the lease, claimed the next delivery, sent the HTTP request, recorded the result and released the lease. The lease had to outlive the HTTP timeout, so its default was two minutes. The design was easy to reason about: one delivery was in flight across the whole fleet at any moment.

That also made the slowest receiver everyone's problem. In the scenario above, the slow tenant receives one delivery in eight, 2.5 a second. Each one holds the lease for half a second, so that tenant alone asks for 1.25 seconds of lease time every second. Every other delivery waits behind it, and the backlog grows for as long as the input continues.

We reran that minute twice on the released 0.1.25.27 image with one replica:

| Receivers | Healthy p95 | Completed per second | Requests unread when input stopped | Drain after input stopped |
| --- | ---: | ---: | ---: | ---: |
| All answer immediately | 6.7 ms, 4.7 ms | 20.01, 20.01 | 1, 1 | 0.02 s, 0.02 s |
| One answers after 500 ms | 51.17 s, 50.12 s | 10.57, 10.67 | 571, 561 | 53.6 s, 52.5 s |

The fleet completed about half of what it was offered, and the healthy tenants' wait grew for the whole minute. A second replica does not add a second lane. In shorter 160-delivery runs recorded in the events server's audit log, two replicas moved healthy p95 from about 7.0 s to 6.6–6.7 s, because the second worker spends its time waiting for the same lease. [Events server audit log](https://github.com/runcycles/cycles-server-events/blob/v0.1.25.32/AUDIT.md#2026-11-28--webhook-dispatch-load-test-on-v012527)

## Per-tenant webhook queues instead of one lease

The guarantee is per tenant, so tenant B's webhook has no reason to wait for tenant A's. The redesign in [PR #187](https://github.com/runcycles/cycles-server-events/pull/187) and [PR #188](https://github.com/runcycles/cycles-server-events/pull/188) splits dispatch into two stages with different scopes.

| Stage | Holds the fleet-wide lease? | What it does |
| --- | --- | --- |
| Admission | Yes, briefly | Resolves the delivery's tenant from its source event and moves its ID from `dispatch:pending` to the tail of that tenant's FIFO. No HTTP request. |
| Ready list | No | Offers each tenant's current head to senders. A tenant has at most one deliverable head across the fleet. |
| Send | No | Up to `DISPATCH_SEND_CONCURRENCY` sends per replica, default 4, each on its own virtual thread. |

A sender claims from the ready list with one Lua script. The script takes an ID only if it is still first in its tenant's FIFO and first in line for its subscription. A system subscription can receive events from many tenants, so sends to one subscription are serialized across replicas even when its tenants differ. The script records the worker's claim token before returning the ID. Every later write for that delivery, whether a retry schedule, an acknowledgement or a quarantine, checks that token. A worker that stalled and lost its claim cannot overwrite the work of the worker that recovered it. [Redis Lua scripting](https://redis.io/docs/latest/develop/programmability/eval-intro/) · [Why Cycles uses Redis Lua](/blog/why-cycles-runs-budget-authority-on-redis-lua)

When a send is acknowledged or its retry is scheduled, the same Redis script promotes the tenant's next delivery to the ready list. The slow tenant still sends one request at a time, because its order requires that. At 500 ms a request, its ceiling is about two deliveries a second. Everyone else proceeds in parallel.

## What the same load test shows now

The events repository ships the load test we used. It runs the worker image, Redis 7 and a Python receiver on a private Docker network. The producer enqueues on a fixed schedule independent of completions, so a slow worker cannot ease its own input. Before reporting latency it checks that every delivery arrived exactly once, in tenant order, and finished `SUCCESS` on its first attempt. [Load test source](https://github.com/runcycles/cycles-server-events/tree/v0.1.25.32/tools/load-test)

We ran each deployment twice with 1,200 deliveries, a minute of input, on the released 0.1.25.27 and 0.1.25.32 images. With 16 tenants the slow tenant receives one delivery in 16, 1.25 a second.

| Deployment | Version | Healthy p95, slow receiver present | Completed per second | Drain after input stopped |
| --- | --- | ---: | ---: | ---: |
| 1 replica, 8 tenants | 0.1.25.27 | 51.17 s, 50.12 s | 10.57, 10.67 | 53.6 s, 52.5 s |
| 1 replica, 8 tenants | 0.1.25.32 | 8.6 ms, 8.3 ms | 15.52, 15.56 | 17.4 s, 17.2 s |
| 2 replicas, 16 tenants | 0.1.25.27 | 9.70 s, 8.94 s | 17.15, 17.34 | 10.0 s, 9.3 s |
| 2 replicas, 16 tenants | 0.1.25.32 | 9.1 ms, 8.8 ms | 20.01, 20.01 | 0.02 s, 0.02 s |

The 17-second drain on one replica of 0.1.25.32 belongs to the slow tenant alone. It was offered 2.5 deliveries a second against a ceiling of two, so its own FIFO grew while the healthy tenants received all 17.5 of their deliveries per second as they arrived. With 16 tenants the slow tenant stays under its ceiling and the queues emptied 20 ms after the last enqueue. On 0.1.25.27 the same 16-tenant mix still reached a healthy p95 of about nine seconds. The slow tenant asked for less lease time there, but every fast delivery also held the lease for its own round trip, so the single lane still fell behind.

The new scheduler is not free. With every receiver answering immediately, healthy p95 on one replica was 8.4–9.9 ms on 0.1.25.32 against 4.7–6.7 ms on 0.1.25.27. Admission and sending are now separate Redis steps, and we have not profiled where the extra few milliseconds go.

All runs used one Docker Desktop host with an AMD Ryzen Threadripper 3990X and the load test's Redis 7 image. They measure how the worker schedules dispatch, not production network latency. <a href="/examples/webhook-dispatch/results.jsonl" download>Download the 16 measured trials (JSON Lines)</a>

## What concurrency broke

A single in-flight delivery hid a set of interleavings that could not happen before. Releases 0.1.25.28 through 0.1.25.32 fixed the ones review and testing found.

**The delivery changed target during the request.** The delivery row in Redis, not the worker's claim, says which subscription a delivery belongs to, and another writer can change it while a request is in flight. The worker now compares the subscription it was admitted for with the current row before recording a result. On a mismatch it discards the result and readmits the delivery behind existing work for its new target. If the old endpoint returned 2xx, it may already have acted, so `cycles_webhook_delivery_retargeted_result_total` counts those responses by status family. [Events 0.1.25.29 release](https://github.com/runcycles/cycles-server-events/releases/tag/v0.1.25.29)

**Completions arrived out of order.** With four sends per replica, the subscription's success, failure and trigger timestamps can be written in any order. Each now keeps the latest occurrence rather than the last write.

**Recovery met a parked follower.** A deferred head, a retry waiting for its deadline and a stale claim recovered from a crashed replica all have to rejoin their tenant's FIFO at their original position. In one randomized Redis run, the PR's verification drained 720 deliveries across 12 tenants and nine subscriptions, including 103 target changes and 144 deferrals, and checked tenant and subscription order at every dispatch. [PR #189 verification](https://github.com/runcycles/cycles-server-events/pull/189)

**The receiver answered and Redis did not.** A final response can arrive and then a Redis write can fail. The worker now saves the outcome on the delivery row so recovery can finish the bookkeeping without a second POST. That case has its own write-up. [The webhook returned 503. What should we retry?](/blog/the-webhook-returned-503-what-should-we-retry)

None of these changes the receiver's side of the contract. Delivery is at least once, and a receiver deduplicates by event ID. [Receiver-side idempotency patterns](/blog/webhook-idempotency-patterns-for-ai-agent-budget-events)

## Polling an idle queue cost 2.26 MB per 200 polls

Each replica polls the ready list every 25 ms to pick up work admitted by other replicas, retries and promoted followers. The claim script ran with `EVAL`, which sends the whole script body on every call. On an empty queue, 200 warm polls sent 2,259,625 bytes to Redis. Switching to `EVALSHA`, which sends the script's SHA-1 digest and falls back to `EVAL` only after a script-cache flush, brought the same 200 polls to 67,825 bytes. The worker's Redis ACL now needs both commands. [Redis EVALSHA](https://redis.io/docs/latest/commands/evalsha/) · [Events server audit log](https://github.com/runcycles/cycles-server-events/blob/v0.1.25.32/AUDIT.md)

## Two matchers for one allowlist

Operators can restrict webhook destinations with `allowed_url_patterns`. The [admin server](/glossary#admin-server) checks a URL when a subscription is created or its URL changes. The events worker checks it again before every send, because DNS and policy can change in between. Both services turned a pattern into one regular expression over the whole URL, with `*` becoming `.*`. A wildcard could therefore cross the host boundary: `https://attacker.net/a.example.com/x` matched `https://*.example.com/*`. The always-on block on private, loopback and metadata addresses still applied, but the allowlist itself was bypassable. [Admin PR #271](https://github.com/runcycles/cycles-server-admin/pull/271)

The fix matches the scheme, host, port, path, query and fragment separately, so a host wildcard stays inside the hostname. Shipping it twice exposed how easily two implementations of one rule drift:

| Change | Where the two services disagreed |
| --- | --- |
| [Events PR #195](https://github.com/runcycles/cycles-server-events/pull/195) | A path `*` matched one segment. Admin's existing patterns needed it to span nested paths. [PR #196](https://github.com/runcycles/cycles-server-events/pull/196) restored admin's behavior before release. |
| Events 0.1.25.31 | Admin accepted a host `*` for IPv6 literals and any spelling of an IPv6 address. Events blocked both, so admin approved subscriptions the worker then refused. 0.1.25.32 aligned them. |

The governance spec gives the example `https://*.example.com/*` but does not define the glob grammar. Until it does, each service carries its own tests for the same bypass and must-match cases, and keeping them in step is a manual review item.

The same release window closed a second gap between checking and sending. The worker validated a destination's resolved addresses, then let the HTTP client resolve the name again. A DNS answer that changed between the two lookups could send the request somewhere the guard never approved. Since 0.1.25.30 the client connects to the address approved for that attempt and keeps the original hostname for TLS and the `Host` header. [Events 0.1.25.30 release](https://github.com/runcycles/cycles-server-events/releases/tag/v0.1.25.30)

## What the upgrade cost operators

Releases 0.1.25.27, 0.1.25.28, 0.1.25.30 and 0.1.25.31 each changed what workers write to Redis, and older workers could not safely share queues with newer ones. Each required stopping all older workers before starting new ones. Exact first-send order across the cutover requires pausing producers and draining the old queues first. Rolling back to 0.1.25.27 or earlier means draining the new queues and deleting a migration counter. Operators also needed new Redis ACL grants for the send-queue keys and the `EVALSHA` path. [Upgrade guide](/how-to/upgrading-cycles#operator-action-matrix) · [Worker rollback procedure](https://github.com/runcycles/cycles-server-events/blob/v0.1.25.32/OPERATIONS.md#rolling-back-tenant-ordered-dispatch)

That is a real cost of shipping a queue redesign as a series of patches. Folding the series into fewer releases would have meant fewer cutovers, but each release fixed something a running fleet could hit. [Deploying the events service](/blog/deploying-cycles-events-service-at-scale)

## Run the slow-receiver load test

The load test needs Docker Compose and the events server repository. The services publish no host ports. Check out the tag, then run one replica with the published 0.1.25.32 image:

```sh
git clone --branch v0.1.25.32 https://github.com/runcycles/cycles-server-events.git
cd cycles-server-events
LOAD_COUNT=1200 docker compose -p dispatch-drill -f tools/load-test/compose.yaml \
  up --build --scale worker=1 --attach load --exit-code-from load
docker compose -p dispatch-drill -f tools/load-test/compose.yaml down --volumes
```

To reproduce the stall, set `EVENTS_IMAGE=ghcr.io/runcycles/cycles-server-events:0.1.25.27` before the same command. Add `LOAD_TENANTS=16` and `--scale worker=2` for the two-replica case. Each JSON line reports one trial. `healthy_p95_ms` excludes the slow tenant. `drain_after_input_s` shows how long the queues took to empty after the last enqueue. The run exits non-zero on any missing, duplicated or out-of-order delivery.

For your own webhook dispatcher, hold one receiver's response for half a second and measure the others from enqueue to receipt. If their latency grows with the length of the run, something in the send path is shared.

**Resources**

- [Webhook event delivery protocol](/protocol/webhook-event-delivery-protocol)
- [Cycles Events Server 0.1.25.28 release notes](https://github.com/runcycles/cycles-server-events/releases/tag/v0.1.25.28)
- [Can one busy tenant slow down everyone else?](/blog/noisy-neighbor-load-test), the same question for the reserve-commit API
