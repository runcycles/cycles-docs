---
title: "Valid Evidence for the Wrong Reservation"
date: 2026-12-07
author: Albert Mavashev
tags:
  - evidence
  - audit
  - runtime-authority
  - agents
  - governance
  - security
description: "A signed agent receipt can pass every hash and signature check and still cite the wrong reservation. These correspondence checks close that verification gap."
blog: true
sidebar: false
featured: false
head:
  - - meta
    - name: keywords
      content: "evidence correspondence, signed receipt verification, CyclesEvidence, agent receipt, reservation_id, dry run reserve, offline verifier, Agent Passport System, APS, budget denial evidence, server_id, agent audit evidence"
---

# Valid Evidence for the Wrong Reservation

An agent asks for authority to spend. A gateway issues a permit receipt that says the action was approved and cites a signed Cycles evidence envelope by hash. Months later an auditor runs an offline verifier over the receipt. The hash of the envelope matches the receipt's reference. The envelope's Ed25519 signature checks out against the [Cycles server](/glossary#cycles-server)'s published key. Every cryptographic check passes.

The envelope is a reserve with `decision: ALLOW`, so far so good. But its request says `dry_run: true`. A dry run evaluates the budget and reserves nothing. The receipt claims budget was held for the action. The evidence it cites proves that budget *would have been* available at that moment, which is a different claim.

Nothing in that envelope was forged. It is genuine, signed evidence. It is just evidence for something other than what the receipt says.

<!-- more -->

## Signed is not the same as relevant

[A 200 OK Is Not an Audit Trail](/blog/a-200-ok-is-not-an-audit-trail) made the case for [signed receipts](/concepts/cycles-evidence-verifiable-audit-for-agent-decisions), and ended with another system binding its own receipt to a Cycles `evidence_id`. [A Valid Signature Doesn't Tell You Who Signed It](/blog/a-valid-signature-doesnt-tell-you-who-signed-it) added the second question: is the signing key actually the server's? Both questions are about the envelope itself. Is it intact, and did the right party sign it?

When another system's receipt cites a Cycles envelope, there is a third question: **does the cited envelope support the claim the receipt makes?** We'll call that *correspondence*. Hash binding proves the receipt points at exactly this envelope content. Signature and signer authority prove the bytes came from the Cycles server. Neither says anything about whether those bytes are the right ones to point at.

This isn't hypothetical. The [Agent Passport System](https://github.com/agent-passport-system/agent-passport-system) (APS), an open protocol and SDK for agent identity, delegation and signed receipts, issues Cycles permit, release and denial receipts that bind to [CyclesEvidence](/glossary#cyclesevidence) envelopes. In October its maintainer [opened a review request](https://github.com/runcycles/cycles-protocol/issues/166) on the [Cycles protocol](/glossary#cycles-protocol): before that change, APS's TypeScript verifier could accept a permit citing an envelope from another [reservation](/glossary#reservation) or another lifecycle stage, as long as the hash and signature checks passed. They added a correspondence check, present in TypeScript SDK 8.0.1 and Python SDK 4.3.0, with [13 published test cases](https://github.com/agent-passport-system/agent-passport-system/tree/ababe0ffc8a1383ccc00691fde6289bc1bd2e70a/tests/v2/payment-rails/cycles-correspondence-vectors), and asked whether the rule matched how Cycles intends envelopes to be used. It did, and the review raised a few more checks worth having. This post walks through all of them.

## The risk: a borrowed approval

Without correspondence checks, any genuine envelope can stand in for the one that should be there. A few ways that happens without anyone forging anything:

- **A different reservation.** The receipt names reservation A and cites the reserve envelope for reservation B, which was approved. Maybe A was denied, maybe it was never made.
- **A different stage.** A permit cites a `commit` envelope for the same reservation. Commit evidence proves Cycles finalized a charge against the budget, not that the action was authorized beforehand.
- **A dry run.** As above: the decision was real, but nothing was reserved.
- **A different server.** The receipt cites a real reserve envelope from another Cycles deployment that happens to use the same reservation ID.

Each one turns a stale, unrelated or borrowed approval into what looks like proof. The cryptography passes because the cryptography is fine. The bug is in the question being asked.

## Check stage and reservation first

APS's rule is the right core, and it's short: when an envelope is supplied, a permit must cite a `reserve` envelope and a release must cite a `release` envelope, and the envelope must name the receipt's own `reservation_id`.

That rule works because of a deliberate choice in [the envelope format](/protocol/cycles-evidence-envelopes-in-cycles). On the wire, commit and release take the reservation ID as a URL path argument, not a body field. CyclesEvidence v0.2 hoists it into the signed payload anyway, so that, in the spec's words, "audit consumers can verify the directional authorization → settlement chain from evidence alone". The paths a verifier compares against are:

| Artifact | Where the reservation ID lives |
|---|---|
| `reserve` | `payload.reserve.response.reservation_id` |
| `commit` | `payload.commit.reservation_id` |
| `release` | `payload.release.reservation_id` |

The envelope spec also helps with malformed input. `artifact_type` is required, and exactly one payload key must be present and must match it, so `artifact_type: reserve` wrapped around a commit payload is invalid before correspondence even runs. And the `ReservePayload` schema encodes three rules about dry runs:

1. A live (non-dry) reserve can't return `decision: DENY`. Live budget denials are HTTP 409 errors.
2. A dry-run reserve must **not** carry `reservation_id` or `expires_at_ms`.
3. A live reserve **must** carry `reservation_id`.

Rule 3 is why one of APS's cases is right to fail: an `ALLOW` reserve envelope with no `reservation_id` and no `dry_run` flag is a malformed live reserve, so `EVIDENCE_CORRESPONDENCE_FIELD_MISSING` is the correct verdict. Rule 2 is why the dry run from the opening fails too. A conforming dry-run envelope has no reservation ID to match, so the reservation comparison rejects it. It's worth a dedicated test case anyway, because "missing field" hides the actual reason, which is that a dry run grants nothing.

## Check the server as well as the ID

Cycles makes no promise that reservation IDs are unique across servers. Two deployments can issue the same ID. So stage and ID alone can't catch a receipt that cites a real envelope from the wrong deployment.

It's worth being precise about what the hash binding already covers. If someone swaps a different envelope in *after* the receipt is signed, the hash no longer matches and the verifier rejects it. The gap is a receipt that cited the wrong server's envelope *when it was created*.

The fix needs one thing the receipt can't supply on its own: an independently expected server. If the verifier knows which Cycles deployment this receipt's issuer uses, it compares the envelope's `server_id` with that, and resolves the signer through that server's JWK Set for the key valid at the envelope's `issued_at_ms`. A `did:cycles` signer also embeds a hash of the envelope's `server_id` and the key ID, so the signer identity is tied to one server. A verifier that only checks the signature against a raw public key gets the spec's `binding_only` result. That's useful when the key was pinned in advance, but it doesn't establish which server issued the envelope.

APS's maintainer has said they'll look at how the expected server is bound to the signed evidence before adding a `server_id` comparison. That's the right order. Comparing `server_id` with a field in the receipt can catch the two records disagreeing, but deciding which deployment to trust has to come from the verifier's own configuration.

## Check the decision and the amount

A permit carries more than a reservation ID. The APS permit in the test cases also records the decision and the reserved amount, and both can be compared directly. Neither is in APS's rule today.

**Decision.** Compare the receipt's decision with `payload.reserve.response.decision`. That catches a permit that reports `ALLOW` for a reservation the server actually granted as `ALLOW_WITH_CAPS`. With caps, the action was approved with limits on [tokens](/glossary#token), steps, tools or cooldown, and a receipt that drops them overstates what was authorized. The APS permit doesn't record the caps themselves, so the decision is the part a verifier can compare.

**Amount.** Compare the whole amount, unit as well as number. Several fields in an envelope look like "the amount", and they mean different things:

| Field | What it means |
|---|---|
| `payload.reserve.request.estimate` | What the caller asked to reserve |
| `payload.reserve.response.reserved` | What the server reserved, when present. This is the one a permit's reserved amount should match |
| `payload.reserve.response.caps` | Present only on `ALLOW_WITH_CAPS`. Limits tokens, steps, tools or cooldown, not the amount |
| `payload.commit.request.actual` | What the caller reported spending at commit |
| `payload.commit.response.charged` | What the budget was actually debited. Can be less than `actual` under the default `ALLOW_IF_AVAILABLE` [overage policy](/glossary#overage-policy) |

`reserved` is optional in the response. If it's absent, the receipt's amount can't be checked against the envelope, and the verifier should say so rather than fall back to `estimate`. If APS or anyone else later issues receipts for budget settlement, they pair with a `commit` envelope, and the amount to compare is `charged`, not `actual`.

## Denials need their own check

APS's current rule skips denial receipts entirely, by design, and one of its 13 cases makes that explicit: a denial receipt citing an `ALLOW` reserve envelope verifies. That's honest about scope, and the consequence is worth stating: the denial receipt verifies while the envelope it cites shows no denial at all. Denials are often [the receipts that matter most](/blog/a-200-ok-is-not-an-audit-trail), so this is the next check to add.

Three kinds of envelope can establish a denial:

- A `decide` envelope with `payload.decide.response.decision` equal to `DENY`.
- A dry-run reserve, with `payload.reserve.request.dry_run` true and `payload.reserve.response.decision` equal to `DENY`.
- An `error` envelope from a live reservation. Live denials never come back as `decision: DENY`. Insufficient budget comes back as an HTTP 409 with `error: BUDGET_EXCEEDED`, and other live denials, such as `OVERDRAFT_LIMIT_EXCEEDED` or `DEBT_OUTSTANDING`, are errors too. When evidence is emitted, each is an `error` artifact.

The third one needs care. Require `payload.error.endpoint` to be `POST /v1/reservations`, but don't stop there. The `error` artifact can wrap any 4xx or 5xx response from decide, reserve, commit or release, and other failures share the endpoint and even the status. `409 IDEMPOTENCY_MISMATCH`, for instance, means the [idempotency key](/glossary#idempotency-key) was reused with a different request, not that budget ran out. The reference server only emits error evidence for budget and lifecycle denials, but a verifier shouldn't depend on emitter policy. Compare the code and status the denial receipt claims with `payload.error.response.error` and `payload.error.http_status`. APS's denial receipts record both, as `cycles.denial_detail.code` and, when present, `cycles.denial_detail.http_status`. Code and status establish the *kind* of failure, and many requests can get the same `409 BUDGET_EXCEEDED`. To tie the receipt to one particular request, also compare `cycles.denial_detail.request_id` with `payload.error.response.request_id` when both are present.

Which of the three envelopes to require depends on what the denial receipt claims. APS records this as `cycles.denial_detail.source`: `ErrorCode` for a live error, `DecisionReasonCode` for a decision. A receipt claiming a live `409 BUDGET_EXCEEDED` should need a matching `error` envelope; a `decide` envelope that happens to say `DENY` doesn't support it. For a decision-based denial, compare the claimed reason with the envelope's `reason_code` when it's present.

APS has said its denial check will use these three sources and compare code and status rather than relying on the endpoint.

## Evidence correspondence in an offline verifier

Putting it together, here's the order for a verifier that does all of the above. It assumes the outer receipt has already been checked: its signature verifies and its signer is an issuer the verifier expects. The receipt issuer and the Cycles envelope signer are separate trust decisions. Each step assumes the previous one passed:

```text
1. Hash binding      re-derive evidence_id: RFC 8785 canonical bytes with
                     evidence_id and signature both set to ""; it must equal
                     the envelope's evidence_id and the receipt's reference
2. Signer key        resolve the key from the expected server's JWK Set for
                     issued_at_ms (a pinned raw key gives binding_only)
3. Signature         Ed25519 over the canonical bytes with evidence_id
                     filled in and signature still ""
4. Envelope shape    artifact_type matches the one payload key; reserve
                     dry-run rules hold
5. Correspondence    by receipt kind:
                     permit  -> reserve: reservation_id, server_id,
                                decision, reserved amount
                     release -> release: reservation_id, server_id,
                                released amount
                     denial  -> by what the receipt claims:
                                live error -> error: endpoint, code,
                                              status, request_id
                                decision   -> decide or dry-run reserve
                                              DENY: reason_code
```

The receipt's reference is the envelope's `evidence_id`, which APS records as `cycles_evidence.cycles_evidence_id_sha256`. If step 1 fails, the envelope isn't the one the receipt committed to, and there's no point asking whether it corresponds. APS reports that case as `EVIDENCE_REF_HASH_MISMATCH` and never reaches the correspondence check, which is the right behavior. Steps 2 to 4 are what [the envelope reference](/protocol/cycles-evidence-envelopes-in-cycles#how-to-verify) and the signer post cover. Step 5 is new, and it's the receipt system's job rather than the Cycles spec's, because only the receipt system knows what its receipt claims.

APS today covers part of this: the hash binding, the envelope signature, the stage and payload-key match, and the reservation ID for permits and releases. Its test cases expect `signature_valid` rather than resolving signer authority, and it reports shape failures with its correspondence reasons. That's a reasonable first version, and it's the part that closes the gap it found.

The test cases are the most reusable part of APS's work. Here's what the 13 published ones cover (the two commit-envelope cases share a row), plus the two the maintainer has committed to adding:

| Case | Expected |
|---|---|
| Permit cites its own reserve envelope | Valid |
| Permit names another reservation | Mismatch on `reservation_id` |
| Permit cites a commit envelope (same or other reservation) | Mismatch on `artifact_type` |
| Reserve envelope missing `reservation_id` | Field missing |
| Envelope missing `artifact_type` | Field missing |
| `artifact_type: reserve` over a commit payload | Mismatch on `payload` |
| Release cites its own release envelope | Valid |
| Release names another reservation | Mismatch on `reservation_id` |
| Release cites a commit envelope | Mismatch on `artifact_type` |
| Release envelope missing `reservation_id` | Field missing |
| Tampered envelope | Hash mismatch, checked first |
| Denial cites an `ALLOW` reserve envelope | Valid (denials not yet checked) |
| *Planned:* permit cites a conforming dry-run reserve | Reject |
| *Planned:* permit says `ALLOW`, envelope says `ALLOW_WITH_CAPS` | Reject |

The deliberately malformed envelopes are re-signed with a published test-only key, so the hash and signature checks pass and each failure reaches the correspondence step. The tampered case is the exception: it isn't re-signed, so it stops at the hash check. That's the part that makes them useful: a test that fails at the signature check tells you nothing about correspondence. If you build a verifier that consumes CyclesEvidence, these cases are a good starting point. They contain APS receipts, so you'd need a small adapter for your own receipt format.

## What correspondence can't tell you

Even with every check above, there's a question the envelope can't answer: was this the action the receipt is about? The Cycles request records its own `action`, such as `{"kind": "model.call", "name": "gpt-4o"}` in APS's fixture. The APS receipt records an `action_ref` in its own namespace. Stage, reservation, server, decision and amount can all match while the two actions are unrelated. Linking them needs a mapping defined by the receipt system, and that's APS's design decision, not something the envelope format can impose.

APS's receipts are candid about this. The permit receipts in the test cases carry a `scope_of_claim` that lists what it does *not* assert: that the reservation was committed, that the governed action completed, or anything about live ledger state after issuance. That's a good habit for any receipt format. Evidence is strongest when it says what it proves and also what it doesn't.

## The takeaway

If your system issues receipts that cite another system's signed evidence, verifying the signature is the start, not the end. Check that the evidence is the right *kind* (stage), for the right *thing* (reservation and server), with the right *outcome* (decision and amount), and write down which of those your verifier actually checks. The same applies inside one organization: an [audit packet](/blog/what-goes-in-an-ai-agent-audit-packet) that bundles receipts and envelopes is only as good as the links between them, and those links have to [survive production](/blog/audit-evidence-has-to-survive-production) too.

## Resources

- [Review request: receipt and envelope correspondence in APS (cycles-protocol #166)](https://github.com/runcycles/cycles-protocol/issues/166)
- [APS Cycles correspondence test cases at ababe0f](https://github.com/agent-passport-system/agent-passport-system/tree/ababe0ffc8a1383ccc00691fde6289bc1bd2e70a/tests/v2/payment-rails/cycles-correspondence-vectors)
- [CyclesEvidence v0.2 specification](https://github.com/runcycles/cycles-protocol/blob/main/cycles-evidence-v0.2.yaml)
- [CyclesEvidence envelopes in Cycles](/protocol/cycles-evidence-envelopes-in-cycles)
- [CyclesEvidence: verifiable audit for agent decisions](/concepts/cycles-evidence-verifiable-audit-for-agent-decisions)
- [A 200 OK Is Not an Audit Trail](/blog/a-200-ok-is-not-an-audit-trail)
- [A Valid Signature Doesn't Tell You Who Signed It](/blog/a-valid-signature-doesnt-tell-you-who-signed-it)
