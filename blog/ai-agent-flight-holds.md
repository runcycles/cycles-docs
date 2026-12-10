---
title: "How Many Flights Can Your AI Agent Hold?"
date: 2026-12-10
author: Albert Mavashev
tags: [agents, action-control, runtime-authority, idempotency]
description: "AI agent flight holds can tie up inventory before checkout. Run a booking drill with Cycles to verify who holds a flight and which placements used a point."
blog: true
sidebar: false
featured: false
head:
  - - meta
    - name: keywords
      content: AI agent flight holds, Meta Muse, OpenAI Dots, Grok Bot, booking inventory, Cycles risk points, booking idempotency
---

# How Many Flights Can Your AI Agent Hold?

“Hold a flight to Chicago while I check with my manager.” Your personal assistant picks the morning departure on the travel site. At the same moment, your work assistant requests the afternoon departure through the booking API. Both flights fit your instructions. Both holds are free. How many flights should appear in your itinerary?

American Airlines permits one held trip per destination and timeframe and says it cancels duplicates. Its free hold is available on select flights booked at least seven days before departure, for up to 24 hours. Borrow the one-trip rule for a booking service of our own. We’ll enforce it when a request arrives, then use Cycles to answer a different question. If a traveler keeps canceling and starting over, how many times can they take inventory off the market? [American Airlines’ hold policy](https://www.aa.com/pubcontent/en_US/plan-travel/extras/hold-your-reservation.html)

<!-- more -->

## Where Muse, Dots, and Grok Bot meet the booking service

Meta gives travel booking as an example of work Muse can do with oversight. Muse can open a browser, fill out forms, and keep working after the user closes the app. A request for the morning flight might arrive while the traveler is already asking a colleague to hold the afternoon one. [Meta’s guide to Muse](https://about.fb.com/news/2026/12/meet-muse-your-personal-ai-agent-now-in-the-eu/)

OpenAI lets admins choose the tools available to Dots and uses a separate agent to check actions that require review. Grok Bot’s guide gives dinner reservations as an example of work its cloud computer can do. An assistant can check that a booking follows instructions. To find out whether another assistant already holds a flight for the same traveler, it needs the booking service’s records. [Dots for Business](https://openai.com/business/dots/) · [Grok Bot overview](https://docs.grok.com/grok-bot/overview) · [Where Cycles fits with Grok Bot](/blog/grok-bot-runtime-authority)

In the drill, a simulated web form and API share one booking handler. Both identify the same traveler. That shared handler is where we can enforce a promise across assistants. A booking made directly with another operator falls outside its reach.

## One active flight hold, three placements a day

| Rule in the drill | What uses up the allowance? | What happens on cancellation? |
| --- | --- | --- |
| **One active hold** per traveler, destination, and travel window | The inventory service atomically claims the slot. A competing request finds it occupied. | The slot opens for another flight. In production, confirmed provider expiry can also free it. |
| **Three successful placements** per traveler per UTC admission day | The handler reserves one caller-assigned `RISK_POINTS` unit before dispatch and commits it when the provider confirms placement. | The point stays spent. The traveler has already used that opportunity to hold inventory. |

Three is our illustrative daily allowance. After three cancellations, the traveler can search for another flight and see an empty itinerary. They have still used all three placements. [Assigning risk points to agent tools](/how-to/assigning-risk-points-to-agent-tools)

**Whose hold is it?** Resolve the traveler from an authenticated account or verified delegation. Let the booking service normalize the destination and travel window. In this example, Chicago on January 15 is a single inventory slot for this traveler, whether the request names the morning or afternoon flight. [Agent identity and user identity](/blog/agent-identity-is-not-user-identity)

**Which day pays?** Use the UTC day on which the service admits the request. A request admitted at 23:59 and accepted at 00:01 spends the earlier day’s point. Keep that scope on retries. Midnight opens a new daily allowance. The January 15 inventory slot remains occupied until the hold ends.

The fixture maps the opaque traveler ID to `app` and the UTC admission day to `workflow` under its test [tenant](/glossary#tenant). Provision that exact three-point ledger before enabling placements for the day. Cycles skips scopes without a budget, so a funded parent could otherwise admit a fourth placement. The choice of scope fields is specific to the fixture. [How Cycles derives budget scopes](/protocol/how-scope-derivation-works-in-cycles)

## Recover the booking outcome after two lost replies

The booking handler obtains a one-point Cycles [reservation](/glossary#reservation) before either route calls inventory. A definitive “slot occupied” releases the unused point. A budget refusal ends that operation before dispatch. Other operations may still have points reserved, so a new request can succeed if a point later becomes available. [How Cycles reserve-commit works](/protocol/how-reserve-commit-works-in-cycles)

Now suppose inventory accepts the evening flight and the reply gets lost. While the handler shows “pending,” the traveler sees the flight on the provider’s itinerary and cancels it there. **An empty itinerary is now consistent with two histories.** The flight might never have been held, or it might have been held and canceled. Only the second history costs a point.

| Missing reply | What the handler checks on retry | What the traveler gets |
| --- | --- | --- |
| The provider’s answer to “place this hold” | Look up the original operation ID. If it confirms placement, commit the reserved point. An unknown outcome stays pending. | The original operation can be confirmed even after cancellation. The canceled flight stays canceled. |
| Cycles’ answer to “commit this point” | Replay the commit with the original reservation ID, idempotency key, and amount. Cycles can return the earlier success. | One charge for the accepted placement. The retry makes no new inventory request to place a hold. |

The inventory slot answers what the traveler holds **now**. The provider’s operation history answers what happened **then**. The successful commit response for the original reservation identifies its charge. The Cycles balance gives the traveler’s total for that UTC admission day. The distinction matters whenever a side effect can be reversed before its caller learns the outcome. [Budget idempotency and downstream side effects](/blog/ap2-open-mandate-consume-once-runtime-idempotency)

## Run the flight-hold drill

Download the <a href="/examples/flight-holds/compose.yaml" download>Compose file</a> and <a href="/examples/flight-holds/drill.py" download>Python drill</a> into an empty directory. With Docker Compose installed, run these commands there.

```sh
docker compose -p cycles-flight-holds run --rm drill
docker compose -p cycles-flight-holds down -v
```

The project starts a local inventory fixture, [Cycles Server](/glossary#cycles-server) 0.1.25.64, and Cycles Server Admin 0.1.25.60 on a private network with no published ports. Each run creates a fresh test tenant. The fixture simulates the two entry points and both lost replies. The commits, replays, and balance reads go to the real Cycles server. No airline or assistant account is needed.

| After this step | Traveler’s itinerary | Placements to date | Provider placement calls | Points spent | Points reserved |
| --- | --- | ---: | ---: | ---: | ---: |
| Web form and API race | Morning or afternoon | 1 | 2 | 1 | 0 |
| Traveler cancels the winner | Empty | 1 | 2 | 1 | 0 |
| Evening flight accepted, provider reply lost | Evening | 2 | 3 | 1 | 1 |
| Traveler cancels while the handler shows pending | Empty | 2 | 3 | 1 | 1 |
| Lookup confirms placement, Cycles commit reply lost | Empty | 2 | 3 | 2 | 0 |
| Handler replays the commit | Empty | 2 | 3 | 2 | 0 |
| Third placement succeeds and is canceled. Fourth is refused. | Empty | 3 | 4 | 3 | 0 |

Look at the two commit rows. By the time the handler retries, the flight is gone and both points are already spent. The provider placement count stays at **three**. The daily charge stays at **two points**. The drill also checks that both commit attempts sent the same reservation ID, key, and amount. The fixture checks the flight name and every counter at each step. Either departure can win the opening race.

## If recovery outlives the booking process

The drill finishes within one reservation lifetime and keeps its booking records in memory. For a service that must recover after a restart, persist the operation ID, authorized booking details, UTC admission-day scope, and Cycles reservation ID before dispatch. One conservative design makes fresh placements for that traveler and admission day wait behind the unresolved operation. Both the website and API must honor that durable block.

If the provider confirms placement, replay the original commit first. A commit can still succeed during the grace period, and an earlier successful commit may simply have lost its reply. Make a separate idempotent accounting correction only after establishing that the original charge never settled and its reservation can no longer settle. Reopen the allowance once the provider’s placement history and the charge for that operation have been reconciled. [Cycles reservation expiry and grace periods](/protocol/reservation-ttl-grace-period-and-extend-in-cycles)

## Resources

If the traveler proceeds to checkout, the next action can carry both a dollar cost and an inventory consequence. See [when one action needs two budgets](/blog/ai-agent-action-cost-and-risk-budgets).
