---
title: "Pre-Call Budget Reservation as a Spring AI Advisor"
date: 2026-05-14
author: Albert Mavashev
tags: [spring-ai, java, integrations, runtime-authority, agents, engineering]
description: "How cycles-spring-ai-starter inserts reserve-commit-release into Spring AI's advisor chain — call advisor, Flux streaming, SubjectResolver, tool gating."
blog: true
sidebar: false
featured: false
head:
  - - meta
    - name: keywords
      content: "Spring AI budget control, Spring AI advisor, ChatClient budget enforcement, CyclesBudgetAdvisor, CyclesBudgetStreamAdvisor, Spring AI multi-tenant agents, jtokkit Spring AI, Spring AI tool gating, SubjectResolver Spring AI, Cycles Spring AI starter"
---

# Pre-Call Budget Reservation as a Spring AI Advisor

A Spring AI agent calling `chatClient.prompt(...).call()` looks like one line of code. Underneath, that one line might decide a tool call, generate a long response, and bill an upstream provider whose pricing can change with little notice. The runtime-authority question is whether the call gets to happen at all, and the answer needs to be decided before the request leaves the JVM.

For a plain Spring Boot service wrapping a raw OpenAI client, we covered that integration shape in [How scalerX.ai Wired Cycles Into a Java Agent Runtime](/blog/how-scalerx-wired-cycles-into-a-java-agent-runtime) — a `@Cycles` annotation on the method that calls the provider. Spring AI changes the shape: there is no single provider call to annotate, because Spring AI already abstracts the call. The right insertion point is Spring AI's own advisor chain.

This post walks through how `cycles-spring-ai-starter` 0.3.1, current at publication, inserts the [reserve-commit lifecycle](/glossary#reservation) into that chain—for non-streaming chat, streaming `Flux`, tools, and the trace correlation that ties it together.

<!-- more -->

::: info Update — 2026-12-29
Use 0.4.4 or later. This post describes 0.3.1. Three behaviours have changed since then, and two parts of the post were wrong.

Changed:

- **Denials.** Since 0.4.1, a live budget denial (HTTP 409) throws `CyclesBudgetDeniedException`. Earlier versions threw `IllegalStateException`, or ran the call without a reservation when `cycles.spring-ai.fail-open=true`.
- **Commit failures.** Since 0.4.0, network errors, 5xx, 429, 401, 403 and expired reservations are queued for recovery, and the call or stream completes normally. Most other 4xx rejections still reach the caller when `fail-open=false`, after the starter releases the reservation.
- **Spring AI's own trace values.** Since 0.4.4, advisor names, conversation ID and tool names stay on chat traces. Versions 0.3.0 to 0.4.3 dropped them.

Corrected:

- **Traces.** This post used to say that you had to attach the Cycles tags yourself, with a builder method that Spring AI does not have. They are on by default; see the [trace section](#trace-correlation-reservation-ids-on-chat-client-observations).
- **Customer routing.** The `SubjectResolver` example used to set the tenant per user, which the server rejects unless the API key belongs to that tenant. It now sets the workspace.

For current setup, see the [integration guide](/how-to/integrating-cycles-with-spring-ai) and the [configuration reference](/configuration/spring-ai-starter-configuration-reference).
:::

## Why an advisor, not an annotation

Spring AI's `ChatClient` already runs every prompt through an ordered chain of `CallAdvisor` (non-streaming) and `StreamAdvisor` (streaming) participants. Each advisor sees the `ChatClientRequest`, can short-circuit, can mutate, or can delegate to `chain.nextCall(request)` / `chain.nextStream(request)`. That chain is where Spring AI itself implements logging, memory, and tool resolution.

For [runtime authority](/glossary#runtime-authority) over agent spend, an advisor is the natural shape: it runs *before* the provider call and gets to surface a denial as a thrown exception that the rest of the chain already knows how to handle. (Spring AI's own `spring.ai.retry.*` retries wrap the underlying `ChatModel`, below the advisor, so the advisor sees one logical call per `ChatClient` invocation regardless of whether the model retries internally.) Annotations sit one level too high — they bind to the calling method, not to the abstraction the framework is built around.

There is one wiring detail that matters in Spring AI 1.0+: simply exposing a `CallAdvisor` as a bean is not enough. The auto-configured `ChatClient.Builder` only picks up advisors via a `ChatClientCustomizer` bean. The starter ships that customizer and attaches both advisors at `HIGHEST_PRECEDENCE + 100` — early enough that a denial short-circuits before any other advisor does meaningful work, late enough that any earlier advisor a user adds gets to inspect the request first.

## The non-streaming advisor: reserve, call, commit, release

The whole `CyclesBudgetAdvisor` lifecycle is two wire calls (reserve, then commit *or* release) around one delegation:

| Step | Cycles wire call | Spring AI hook |
|---|---|---|
| Pre-call | `POST /v1/reservations` (subject + action + estimate) | `CallAdvisor.adviseCall(...)` |
| Call | (delegate) | `chain.nextCall(request)` |
| Commit on success | `POST /v1/reservations/{id}/commit` with actual | After `nextCall` returns |
| Release on error | `POST /v1/reservations/{id}/release` | Catch block, re-throw original |

The flow that matters is what "actual" means on commit. v0.2.0 made this real, in this order:

1. With `estimate-unit=TOKENS` and a total in `ChatResponse.Usage`, the advisor commits that total.
2. Otherwise, with `input-cost-per-token` or `output-cost-per-token` configured, it commits the cost of the reported prompt and completion tokens.
3. In every other case, including the default configuration and usage with neither count, it commits `default-estimate`. When the provider is silent, under-billing with a zero commit would be worse than admitting we are estimating.

In the first two cases, literal zeros commit zero, because a real "no work done" response should not be inflated to the estimate. A provider module that reports missing usage as zeros commits zero too.

The denial path is the more interesting one. When a budget denies the call, the advisor throws `CyclesBudgetDeniedException` (since 0.4.1; see the update above) and `chain.nextCall` is never called. The LLM call never happens, the provider is never hit, and the agent's caller gets a typed exception that says *why* (for example `BUDGET_EXCEEDED`, `BUDGET_FROZEN` or `DEBT_OUTSTANDING`). That is the property an annotation-on-a-method can't give you cleanly when the call is several layers down the framework.

```java
@Service
public class OrderAgent {
    private final ChatClient chatClient;

    public OrderAgent(ChatClient.Builder builder) {
        this.chatClient = builder.build();   // advisor auto-attached
    }

    public String summarize(String order) {
        // CyclesBudgetAdvisor reserves before this hits the provider.
        // On denial, throws — the provider call never happens.
        return chatClient.prompt()
                .user("Summarize: " + order)
                .call()
                .content();
    }
}
```

That is the entire integration for the simple case. No annotations, no proxies, no manual wrapper.

## The streaming advisor: per-subscription reservation, fail-closed commit

Streaming changes the shape because the lifecycle is no longer scoped to a method return. `chatClient.prompt(...).stream()` returns a stream-spec on which `.chatResponse()` yields a `Flux<ChatResponse>` (or `.chatClientResponse()` yields a `Flux<ChatClientResponse>`). The reservation has to start when something subscribes, the commit has to fire when the upstream completes, and the release has to fire on cancellation, error, or assembly failure. There are several places where naive code leaks reservations:

- **Assembled but not subscribed.** Code that builds a `Flux` and then never subscribes — common in conditional pipelines — would otherwise create an orphan reservation.
- **Resubscribed.** A `Flux` that gets retried with `.retry(...)` would otherwise re-use the original reservation against a new attempt.
- **Commit failure.** If the commit call fails after the stream emits `onComplete`, the subscriber has already seen completion — but the budget side is in an inconsistent state.

`CyclesBudgetStreamAdvisor` handles each. The pseudocode below mirrors the operator order in the production source — `doOnError` and `doOnCancel` attach to the upstream *before* the commit `Mono` is concatenated, and that ordering matters for the failure semantics described below:

```text
// Illustrative — element-type adaptation around concatWith elided.
Flux.defer(() -> {
    var reservationId = reserveSync(request);                        // per-subscription
    return chain.nextStream(request)
        .doOnNext(lastResponse::set)
        .doOnError(e -> release(reservationId, "stream_error"))      // upstream errors only
        .doOnCancel(()  -> release(reservationId, "cancelled"))
        .concatWith(commitThenEmptyOrError(reservationId));          // commit, or propagate commit failure as onError
});
```

`Flux.defer` is the per-subscription gate: nothing reserves until something subscribes, and a resubscribe produces a fresh reservation. The commit step composed via `concatWith` runs after the upstream emits `onComplete` but *before* the subscriber sees the terminal signal — that is the fail-closed property. If the commit fails, the subscriber gets `onError` instead of `onComplete`, matching the non-streaming advisor's contract on the caller-facing signal. The commit failure does *not* fire the upstream `doOnError` handler — that handler is attached before the commit `Mono` is concatenated, so it observes only upstream errors. Commit-failure cleanup therefore relies on server-side reservation TTL expiry rather than an explicit `release` call. The tradeoff is deliberate: the subscriber sees the failure correctly, the reservation is left to expire, and the alternative — wiring an extra `doOnError` *after* `concatWith` to release on commit failure — would couple the release path to a signal the production advisor has chosen not to handle. If `chain.nextStream` itself throws during assembly after the reservation succeeded, the advisor releases and re-throws.

That is the 0.3.1 behaviour. Since 0.4.0, most commit failures are queued for recovery and the stream completes normally; only a genuine 4xx rejection with `fail-open=false` still surfaces as `onError`, and the starter releases that reservation explicitly.

Denials surface as `onError` to the subscriber rather than synchronous throws. So do other reservation failures, unless `fail-open=true` lets the stream run without a reservation. That is the reactive-idiomatic shape; callers handle it with `.onErrorResume(...)` like any other reactive failure.

## SubjectResolver: routing the subject per request

v0.2.0 read the Cycles `Subject` ([tenant](/glossary#tenant)/workspace/app) from properties on every reservation. Every chat call from a given application got the same subject. For an internal tool that's fine; for a SaaS agent it is the wrong default — every customer's spend would attribute to the same scope.

v0.3.0 added `SubjectResolver`, a functional interface invoked per request:

```java
@Bean
public SubjectResolver customerSubjectResolver(CyclesProperties defaults) {
    return request -> {
        var auth = SecurityContextHolder.getContext().getAuthentication();
        return Subject.builder()
                .tenant(defaults.getTenant())
                .workspace(auth != null && auth.isAuthenticated()
                        ? customerIdOf(auth) : defaults.getWorkspace())
                .app(defaults.getApp())
                .build();
    };
}
```

`customerIdOf` stands for your own lookup from the login to a stable customer ID. Don't use the login name itself: users of one customer would get separate workspaces, and the server rejects characters such as `@`. Spring Security reports an anonymous request as authenticated, so the lookup has to handle that case too.

The advisor calls the resolver for each call. The resolver runs on the thread that makes the call or subscribes to the stream, so the security context must be available there. The default `PropertiesSubjectResolver` is registered via `@ConditionalOnMissingBean`, so the auto-configured default backs off when you register your own bean. The same resolver fires on both chat advisors. One caveat the starter is explicit about: on the tool-gating path the `request` parameter is `null` (the tool callback doesn't carry a `ChatClientRequest`), so implementations should fall back to a default when `request == null`.

Each call's reservation books against the calling customer's workspace, so a budget on that workspace limits that customer. The tenant stays fixed for a reason: the server rejects a subject whose tenant differs from the API key's tenant, and the auto-configured client uses one key. For [per-tenant isolation](/blog/multi-tenant-ai-cost-control-per-tenant-budgets-quotas-isolation), where each customer is its own Cycles tenant, every call needs that tenant's key; the [multi-tenant SaaS guide](/how-to/multi-tenant-saas-with-cycles) shows that setup in Python and TypeScript.

## PromptTokenEstimator: real BPE, not chars/4

The cleanest case for a pre-call estimate is `prompt-chars / 4`. It is roughly correct for English text on OpenAI BPE tokenizers, and it costs nothing. It is also wrong in several common situations:

- **CJK content.** A character is often one token, not a quarter — the estimate can run several times low.
- **Code and JSON.** Token density differs from natural text. Estimate drifts in either direction.
- **Non-BPE tokenizers.** Anthropic and Gemini use different tokenizers; `chars / 4` is a guess about OpenAI applied to a different model.

v0.3.0 makes the estimator pluggable. The starter ships a [jtokkit](https://github.com/knuddelsgmbh/jtokkit)-based implementation; opt in by setting the encoding and adding jtokkit as an explicit dep:

```yaml
cycles:
  spring-ai:
    estimate-from-prompt: true
    input-cost-per-token: 250        # $2.50/1M tokens × 100M microcents/USD
    output-cost-per-token: 1000      # $10.00/1M tokens × 100M microcents/USD
    token-estimator-encoding: o200k_base    # gpt-4o family
```

```xml
<dependency>
    <groupId>com.knuddels</groupId>
    <artifactId>jtokkit</artifactId>
    <version>1.1.0</version>
</dependency>
```

Two failure modes worth calling out: setting `token-estimator-encoding` without jtokkit on the classpath logs a WARN at startup and falls back to chars/4 — the misconfig is visible at boot, not at first call. An unknown encoding name fails bean initialization at startup. Both behaviors choose explicit startup signal over the kind of silent under-billing that creates [estimate drift](/blog/estimate-drift-silent-killer-of-enforcement) you can't audit out later.

For Anthropic, Gemini, or anything else that doesn't speak OpenAI BPE, register your own `PromptTokenEstimator` bean and the jtokkit default backs off.

A note on the math: `Unit.java` defines `1 USD = 100,000,000 USD_MICROCENTS`. So $2.50 per 1M tokens is `2.50 × 100,000,000 / 1,000,000 = 250` microcents per token, not 25. The starter's v0.3.0 README example was off by 10x and was corrected in v0.3.1 (a documentation-only patch release); the formula above is the canonical conversion.

## Tool gating: opt-in, separable in audit

Chat reservations cover prompt cost, but agents that call tools incur cost *and* exposure on each tool call too. Spring AI's `ToolCallback` is the unit to gate, but Spring AI does not expose a hook to auto-decorate every registered tool — so tool gating is opt-in by design.

```java
@Configuration
class ToolWiring {
    @Bean
    ToolCallback getWeatherTool(CyclesToolGate cyclesToolGate,
                                Method reflectedMethod,            // your real Method
                                WeatherService weatherTarget) {     // your tool target
        // Illustrative — the real builder also needs schema bits
        // and any other ToolDefinition fields your tool requires.
        ToolCallback raw = MethodToolCallback.builder()
                .toolDefinition(ToolDefinition.builder().name("get_weather").build())
                .toolMethod(reflectedMethod)
                .toolObject(weatherTarget)
                .build();
        return cyclesToolGate.wrap(raw);
    }
}
```

`CyclesToolGate.wrap(...)` returns a `CyclesToolCallback` that runs the reserve-commit lifecycle around the wrapped tool's `call`. Tool reservations report `tool.call` as `action.kind` and `spring-ai-tool:<tool-name>` as `action.name`—distinct from chat's `llm.chat` / `spring-ai-chat`, so they're separable in audit history. A platform operator looking at a tenant's reservation log can answer "how much of this tenant's spend was tool calls vs. chat" without parsing free text.

One honest limitation: tool callbacks don't expose token usage to the gate, so the current commit uses `default-estimate` as actual. For tools whose cost is fixed-price or close enough to be approximated with one number, that is fine. For tools that wrap a variable-cost downstream API, the commit is a placeholder and the per-call accuracy needs to come from elsewhere (a dedicated metering call, or a future starter extension point). If a tool internally calls an LLM via the auto-configured `ChatClient`, that call goes through the chat advisor and the LLM cost lands on the right scope through a different path — but only via the auto-configured `ChatClient`. Tools that bypass it (raw provider SDKs, hand-built `ChatClient.Builder` instances that omit the starter's `ChatClientCustomizer`) skip the chat-advisor reservation. Cycles then sees only the tool gate's `default-estimate`, or nothing if the tool isn't wrapped, and not the real LLM cost.

## Trace correlation: reservation IDs on chat-client observations

Spring AI emits Micrometer observations on every `ChatClient` call. The starter ships `CyclesChatClientObservationConvention`, which extends Spring AI's default convention and appends low-cardinality Cycles attribution tags — `cycles.tenant`, `cycles.workspace`, `cycles.app`, `cycles.action_kind`, `cycles.action_name` — on every chat-client observation. v0.3.0 added one more: `cycles.reservation_id`, as a high-cardinality `KeyValue` on the observation of each call that holds a reservation.

That single tag is what closes the [trace ↔ reservation](/blog/w3c-trace-context-ai-agent-debugging) correlation loop. The trace tells you what your agent did and how long it took. The Cycles reservation log tells you what it cost and which scope booked it. With `cycles.reservation_id` on the span, you can pivot from a slow trace to the matching reservation, or from an over-budget tenant's reservations to the traces that produced them.

The starter registers the convention as a bean, and Spring AI attaches it to the auto-configured `ChatClient.Builder`. If the application has an `ObservationRegistry`, the tags are on its chat traces without extra code. Check that you want them there, because everyone who can read the traces can see them. The tenant, workspace and app tags are the configured defaults, even with a custom `SubjectResolver`; the reservation ID leads to the subject that was charged. From 0.3.0 to 0.4.3, the convention also dropped Spring AI's own high-cardinality values: advisor names, conversation ID and tool names. 0.4.4 keeps them. To leave the Cycles tags off, provide your own primary convention:

```java
@Bean
@Primary
ChatClientObservationConvention chatClientObservationConvention() {
    return new DefaultChatClientObservationConvention();
}
```

If your tracing backend bills by unique tag-value combinations, set `cycles.spring-ai.emit-reservation-id-on-trace=false` to keep the low-cardinality tags but drop the per-call reservation id. Since 0.4.4, this does not remove Spring AI's own values, such as the conversation ID; filter those with a Micrometer `ObservationFilter`.

## What you get, end to end

Connecting the pieces: a `ChatClient` autowired from the Spring-AI-configured builder gets the call and stream advisors automatically. Per-request `Subject` routing comes from a `SubjectResolver` bean. Pre-call estimates are a fixed `default-estimate` unless you turn on prompt-based sizing, with `chars / 4`, jtokkit or your own estimator. Tool calls are gated when you wrap the `ToolCallback`. Reservation IDs appear on the observations of calls that hold a reservation, unless you turn off `emit-reservation-id-on-trace` or replace the Cycles convention.

Chat call sites need no code changes — building from the auto-configured `ChatClient.Builder` is enough. Tool gating is a deliberate opt-in that touches the wiring layer but not the call sites themselves. The same pattern the [scalerX integration](/blog/how-scalerx-wired-cycles-into-a-java-agent-runtime) applied to raw OpenAI calls in plain Spring Boot, now sitting one layer higher in the Spring AI advisor chain — at the framework's own advisor extension point.

For the broader picture of where this fits — why pre-execution authority differs from observability layers, and why [governance lives at the runtime](/blog/what-is-runtime-authority-for-ai-agents) rather than the framework — the runtime-authority pillar covers it.

## Resources

- [`cycles-spring-ai-starter` on GitHub](https://github.com/runcycles/cycles-spring-ai-starter) — source, releases, integration tests.
- [`cycles-spring-ai-starter` on Maven Central](https://central.sonatype.com/artifact/io.runcycles/cycles-spring-ai-starter) — `0.3.1` current at publication.
- [Spring AI advisor reference](https://docs.spring.io/spring-ai/reference/api/advisors.html) — the framework abstraction the starter plugs into.
- [Cycles Protocol](https://github.com/runcycles/cycles-protocol) — the open spec for runtime budget and action authority.
- [How scalerX.ai Wired Cycles Into a Java Agent Runtime](/blog/how-scalerx-wired-cycles-into-a-java-agent-runtime) — the same lifecycle, applied at the plain Spring Boot / raw provider layer.
- [What is Runtime Authority for AI Agents?](/blog/what-is-runtime-authority-for-ai-agents) — the conceptual baseline.
