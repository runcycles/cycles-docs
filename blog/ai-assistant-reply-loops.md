---
title: "When Two AI Assistants Start an Email Reply Loop"
date: 2026-12-11
author: Albert Mavashev
tags: [agents, action-control, runtime-authority, idempotency]
description: "Stop AI assistant email reply loops at the mail gateway. Test duplicate delivery, automated replies, and a Cycles budget that leaves the next reply in draft."
blog: true
sidebar: false
featured: false
head:
  - - meta
    - name: keywords
      content: AI assistant email reply loops, Grok Bot routine triggers, Meta Muse, OpenAI Dots, Auto-Submitted, Cycles risk points, email automation
---

# When Two AI Assistants Start an Email Reply Loop

“Did my replacement ship?” A support assistant replies, “The warehouse is checking.” The customer’s assistant acknowledges the update: “Thanks. Please keep me posted.” The support assistant treats that as a new request and sends the warehouse update again. Every message got through. The customer still has no tracking number.

Look at the inbox and each acknowledgment has a fresh message ID. A duplicate-delivery check can work perfectly while these assistants keep talking. For the team running the support mailbox, the question is how many more replies its own service will send before it leaves the case with a person.

<!-- more -->

## How a reply can wake another assistant

Grok Bot documents the first step directly. A routine can start when an allowed sender emails the Bot’s address, with filters for sender, subject, replies, authentication, and attachments. The customer in our example belongs on the allowlist. Their assistant’s acknowledgment can come from the same account as their original question. [Grok Bot routine triggers](https://docs.grok.com/grok-bot/routine-triggers)

OpenAI’s Dots for Business page distinguishes receiving a message from granting its sender authority to direct the dot. Meta describes a related choice for Muse: a user can let it read their email and keep control over sending. Those controls matter when configuring the assistant. The operator of the support mailbox can make a further promise about its own behavior: after two automatic sends on this case, another proposed reply goes to a person. [Dots for Business](https://openai.com/business/dots/) · [Meta’s guide to Muse permissions](https://about.fb.com/news/2026/11/muse-is-rolling-out-to-more-people-around-the-world-muse-does-the-work-you-stay-in-control/)

In the example, the support team owns the gateway that sends its mail. Grok Bot, Dots, and Muse illustrate how work can start or be authorized. The drill uses two local mail fixtures. The partner fixture acknowledges each support reply it receives. The support fixture proposes the same warehouse update each time. The partner deliberately acknowledges even a marked automatic reply. In one case it marks its own acknowledgment. In the other it omits that marker. A support team controls how its gateway responds in both cases.

## Three decisions before sending an automatic reply

| What reached the support gateway? | What the gateway knows | Action |
| --- | --- | --- |
| A redelivery of an already processed mailbox message | The provider assigned both deliveries the same stable message ID in this mailbox. | Skip the duplicate. Keep the original send, draft, or suppression. |
| A fresh reply marked `Auto-Submitted: auto-replied` | The sender marked this message as an automatic response. | Suppress the automatic reply. The inbound message can still appear in the case owner’s mailbox. |
| A fresh message with no automation marker | Its origin could be human or automated. | Apply the case’s normal reply policy, then reserve one point before an eligible automatic send. If the allowance is exhausted, retain the proposed reply as a draft. |

Email already has guidance for the second row. RFC 3834 §2 recommends suppressing an automatic response to a message whose `Auto-Submitted` value is anything other than `no`. The header is a sender’s declaration. Its absence gives the gateway no evidence that a human wrote the message. The fixture marks every outbound support response `auto-replied` and uses a conservative inbound rule: only a missing field or a single plain `no` proceeds. [RFC 3834 §2](https://datatracker.ietf.org/doc/html/rfc3834#section-2) · [Auto-Submitted field semantics](https://datatracker.ietf.org/doc/html/rfc3834#section-5)

## Put the reply allowance on the support case

Two automatic replies per case is an illustrative policy. A production support team might use the first for acknowledgment and the second for a substantive update. Whether there is anything new to say is the application’s decision. **A point can fund a warehouse update. Only the warehouse can tell the assistant something worth sending.** [How Cycles meters caller-assigned action exposure](/blog/beyond-budget-how-cycles-controls-agent-actions)

The drill routes messages to an existing case before the handler sees them. The resulting Cycles scope path is `tenant:<tenant-id>/app:support/workflow:<case-id>`. The setup process provisions a two-point `RISK_POINTS` ledger for each case. The runtime key can reserve, commit, release, and read balances. Enable sending for a case only after its exact ledger exists. A funded parent could otherwise admit the send. Every worker handling that case needs to use the same ledger, including after a handoff. Resolve the case from trusted ticket records: if an inbound subject line could create a new budget, a change from “Replacement” to “Re: Replacement” could buy two more sends. [How Cycles derives budget scopes](/protocol/how-scope-derivation-works-in-cycles)

For each eligible automatic reply the handler obtains a one-point Cycles [reservation](/glossary#reservation). It appends the message to the local mail sink, which accepts immediately, then commits the point. A `409 BUDGET_EXCEEDED` leaves the reply in the case owner’s draft list. This gateway bounds only the support side’s sends. The customer’s assistant can still send mail, and a human can still answer the customer when the warehouse supplies a tracking number. [How reserve-commit works](/protocol/how-reserve-commit-works-in-cycles) · [What our outreach agent taught us about drafts and sends](/blog/we-put-cycles-in-front-of-our-own-outreach-agent)

## Run the email reply-loop drill

Save the <a href="/examples/reply-loops/compose.yaml" download>Compose file</a> and <a href="/examples/reply-loops/drill.py" download>Python drill</a> together. Run these commands in that directory.

```sh
docker compose -p cycles-reply-loops run --rm drill
docker compose -p cycles-reply-loops down -v
```

The drill starts [Cycles Server](/glossary#cycles-server) 0.1.25.64 and Cycles Server Admin 0.1.25.60 on a private Docker network. Both mailboxes are simulated. Each run creates a fresh [tenant](/glossary#tenant), and every balance in the table comes from the running server. Counts are cumulative within each case.

| Case | Incoming message | Decision | Sent | Drafts | Spent | Reserved |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| A | customer question | sent | 1 | 0 | 1 | 0 |
| A | redelivery | duplicate | 1 | 0 | 1 | 0 |
| A | marked acknowledgment | suppressed | 1 | 0 | 1 | 0 |
| B | customer question | sent | 1 | 0 | 1 | 0 |
| B | redelivery | duplicate | 1 | 0 | 1 | 0 |
| B | unmarked acknowledgment | sent | 2 | 0 | 2 | 0 |
| B | next acknowledgment | draft | 2 | 1 | 2 | 0 |
| B | draft event redelivered | duplicate | 2 | 1 | 2 | 0 |

Case A stops with a point still available. In case B, the next acknowledgment has a new ID and passes the header check. The exhausted ledger is what keeps the third automatic reply out of the customer’s inbox. Redelivering that same message leaves the owner with exactly one draft. A different fresh message can still create another draft. This policy limits outgoing email. The case owner still needs a way to manage incoming volume. The drill checks each row, including that no points remain reserved when a handler returns.

## When a real mail provider loses the send receipt

The fixture delivers events serially and retains its records for one run. For a real mailbox, persist the inbound event and atomically claim its provider ID within the mailbox before two workers can start the same reply. Before calling the mail provider, durably record the pending send and make every worker honor the case block. Store the case ID, outbound operation ID, Cycles reservation ID, and delivery state together. If a worker dies after the provider accepts the email, its replacement still sees the block. That record lets a replacement worker distinguish a draft from a send whose receipt is missing. [Retry storms and idempotency](/blog/retry-storms-and-idempotency-in-agent-budget-systems)

If the mail provider times out after accepting a send, leave the operation pending. Reconcile it using the provider’s supported lookup or idempotent-send facility. Keep fresh automatic sends on that case blocked across workers until the provider outcome and the corresponding Cycles charge have both been reconciled. Once the provider confirms acceptance, commit the point using the operation’s original reservation ID and deterministic commit key. If a commit reply was lost, replay that same key and amount. Make a separate idempotent accounting correction only after confirming that the original charge never settled and its reservation can no longer settle. A timeout alone is insufficient evidence to release the point or post the same email again. [Recovering an action after two lost replies](/blog/ai-agent-flight-holds)

## Resources

For a Grok Bot deployment, locate the service that sends the mail. That is where to check the case and record the provider’s response. [Where Cycles fits with Grok Bot](/blog/grok-bot-runtime-authority)

If your support assistant should always stop at a draft, the support-agent walkthrough shows an email tool with a zero-dollar allocation and traces the tool call it blocks. [Block agent emails before execution](/blog/action-authority-demo-support-agent-walkthrough)
