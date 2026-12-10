---
title: "How Many Flights Can Your AI Agent Hold?"
date: 2026-12-10
author: Albert Mavashev
tags: [agents, action-control, runtime-authority, idempotency]
description: "See how a booking service can limit AI agent flight holds across assistants, meter repeat placements with Cycles, and recover a hold after a lost reply."
blog: true
sidebar: false
featured: false
head:
  - - meta
    - name: keywords
      content: AI agent flight holds, Meta Muse, OpenAI Dots, Grok Bot, booking inventory, Cycles risk points, booking idempotency
---

# How Many Flights Can Your AI Agent Hold?

“Hold the morning flight to Chicago while I check with my manager.” Your personal assistant opens the travel site. At the same moment, your work assistant requests a hold on the afternoon departure through the booking API. Both requests are on your behalf. Neither charges your card. How many flights should appear in your itinerary?

American Airlines has a concrete answer for its own service. It offers free holds of up to 24 hours on select flights booked at least seven days before departure. It permits one held trip per destination and timeframe and says it cancels duplicates. That published rule gives us a policy to test in a mock booking service. We’ll race two requests for one traveler, then use Cycles to count how often that traveler can place a new hold. [American Airlines’ hold policy](https://www.aa.com/pubcontent/en_US/plan-travel/extras/hold-your-reservation.html)

<!-- more -->

## What Muse, Dots, and Grok Bot bring to the booking desk

Meta describes Muse opening a browser, filling out forms, and helping book travel under the user’s oversight. Muse can keep working after the app closes and return when it needs approval. A travel site can receive a request well after the traveler first described the trip. [Meta’s guide to Muse](https://about.fb.com/news/2026/12/meet-muse-your-personal-ai-agent-now-in-the-eu/)

OpenAI describes Dots taking on ongoing work, with admins choosing the tools available and a separate review agent checking actions that require review. Grok Bot’s guide gives dinner reservations as an example of work its cloud computer can do. For either assistant to tell the traveler which flight is already held, it needs the booking service’s current inventory. Two assistants can each review a valid request while the traveler has room for just one hold. [Dots for Business](https://openai.com/business/dots/) · [Grok Bot overview](https://docs.grok.com/grok-bot/overview) · [Where Cycles fits with Grok Bot](/blog/grok-bot-runtime-authority)

All three are examples of the kinds of clients a booking team might encounter. The website and API in the drill below are local stand-ins. The enforcement point belongs to the booking service, where it can see the traveler and the inventory change regardless of which assistant requested it.

## One active flight hold, three placements a day

Give the mock service two rules. The first protects inventory at one moment. The second limits how often the same traveler can take inventory out of circulation.

| Booking rule | What counts | Who enforces it |
| --- | --- | --- |
| One active hold per traveler, destination, and travel window | A confirmed hold occupies the slot until cancellation. In production, provider-confirmed expiry also frees it. | The inventory service atomically claims the slot. Both entry points use it. |
| Up to three successful placements per traveler per UTC day | Each accepted placement costs one caller-assigned `RISK_POINTS` unit. A later cancellation leaves that charge in place. | The booking handler reserves against the same Cycles ledger for both routes. |

Three placements is an illustrative allowance. With a morning flight already held, a second request for the afternoon should return “already holding a flight” even if the traveler has points left. Conversely, a traveler who has placed and canceled three holds has an empty itinerary and has used the day’s allowance. They can keep searching for flights. [Assigning risk points to agent tools](/how-to/assigning-risk-points-to-agent-tools)

Derive the traveler from an authenticated account or verified delegation. Resolve the destination and travel window using the booking service’s rules. The drill groups Chicago departures on the same travel date and fixes one UTC placement day. Its Cycles subject puts the traveler in `app` and the placement day in `workflow` under the test [tenant](/glossary#tenant). A deployed service would provision the three-point ledger for each traveler and day and persist that original scope on retries across midnight. Both assistants spend from that ledger. The active-slot check still applies when the calendar rolls over. [Agent identity and user identity](/blog/agent-identity-is-not-user-identity)

## What to do when the provider loses the reply

Before asking inventory to place a hold, the handler obtains a one-point Cycles [reservation](/glossary#reservation). An accepted hold costs one point, so the handler commits it. If inventory reports that the slot was already occupied, the handler releases the unused point. If Cycles refuses the reservation, the request ends before it reaches inventory. Points can also be temporarily unavailable while other placements are in progress. Check spent and reserved balances before telling the traveler they have used the whole day’s allowance. Keep this check on every write path covered by the promise, including the service behind the web form. A purchase made directly on another operator’s site is outside that service’s reach. [How Cycles reserve-commit works](/protocol/how-reserve-commit-works-in-cycles)

Now drop the reply immediately after inventory accepts the evening flight. The traveler’s itinerary already contains it. The booking handler only knows it sent the request. Return a pending result and keep the operation ID and Cycles reservation ID together. On retry, look up the **original operation** with the provider. A confirmed placement lets the handler commit the point, even if someone has since canceled the itinerary. Merely seeing an empty itinerary would leave both possibilities open. [Budget idempotency and downstream side effects](/blog/ap2-open-mandate-consume-once-runtime-idempotency)

The drill settles within the budget reservation’s lifetime. For a production service, persist a unique operation ID, its authorized booking details, its day scope, and its Cycles reservation ID before dispatch. One conservative design serializes fresh placements for that traveler and placement day behind the outstanding operation. Keep that block in durable storage until the provider outcome and ledger settlement are known. A process crash or an expired Cycles reservation can then leave work for a recovery worker, while the other route still sees the block. A confirmed placement whose budget reservation has expired needs a separate, idempotent accounting correction before the service reopens the allowance. Retrying the provider mutation with a fresh ID could create a second hold. [Cycles reservation expiry and grace periods](/protocol/reservation-ttl-grace-period-and-extend-in-cycles)

## Run the flight-hold drill

Save the <a href="/examples/flight-holds/compose.yaml" download>Compose file</a> and <a href="/examples/flight-holds/drill.py" download>Python drill</a> together in an empty directory. With Docker Compose installed, run these commands there. The project uses a private network with no published ports, creates a fresh test tenant on each run, and makes no airline or assistant calls.

```sh
docker compose -p cycles-flight-holds run --rm drill
docker compose -p cycles-flight-holds down -v
```

The website and API are two concurrent callers of the same booking handler. The inventory fixture keeps a history by operation ID. The point balances below come from [Cycles Server](/glossary#cycles-server) 0.1.25.64, using Cycles Server Admin 0.1.25.60 for setup. The fixture exercises cancellation and immediate retry within one process. Provider expiry, midnight rollover, and recovery after a restart are production design considerations.

| After this step | Traveler’s itinerary | Successful placements to date | Cumulative provider placement calls | Points spent | Points reserved |
| --- | --- | ---: | ---: | ---: | ---: |
| Website and API race for Chicago | Morning or afternoon | 1 | 2 | 1 | 0 |
| Traveler cancels the winner | Empty | 1 | 2 | 1 | 0 |
| Provider holds evening flight, reply is lost | Evening | 2 | 3 | 1 | 1 |
| Caller retries the same operation | Evening | 2 | 3 | 2 | 0 |
| Traveler cancels evening, places and cancels a third hold, then requests a fourth | Empty | 3 | 4 | 3 | 0 |

Read across the retry row. The itinerary still shows the evening flight. The provider has received exactly three placement calls, the same count as before the retry. One reserved point moved to spent. In the last row there is room for a flight in the itinerary, but the fourth placement never reaches the provider. A booking team can verify recovery in the traveler’s itinerary, the provider’s operation history, and the Cycles balance.

## Resources

For another action that outlives the agent run, see [who retains access to a file an agent shares](/blog/ai-agent-file-sharing). For an action that carries both a dollar cost and an inventory consequence, see [when one action needs two budgets](/blog/ai-agent-action-cost-and-risk-budgets).
