---
title: "Spring AI Starter Configuration Reference"
description: "Configure Cycles Spring AI chat and tool gates, token estimates, failure behavior, subject routing, and trace-to-reservation correlation."
---

# Spring AI Starter Configuration Reference

This page is the complete configuration reference for `io.runcycles:cycles-spring-ai-starter` 0.4.5. The authoritative implementation is [`CyclesSpringAiProperties`](https://github.com/runcycles/cycles-spring-ai-starter/blob/main/cycles-spring-ai-starter/src/main/java/io/runcycles/client/java/springai/autoconfigure/CyclesSpringAiProperties.java).

The integration uses two property namespaces:

- `cycles.*` configures the underlying `cycles-client-java-spring` client, including the server URL, API key, subject defaults, HTTP timeouts, and retries.
- `cycles.spring-ai.*` configures the Spring AI advisors, token accounting, tool labels, failure behavior, and tracing.

See [Spring Client Configuration](/configuration/client-configuration-reference-for-cycles-spring-boot-starter) for the underlying `cycles.*` namespace.

## Minimal configuration

```yaml
cycles:
  base-url: http://localhost:7878
  api-key: ${CYCLES_API_KEY}
  tenant: acme
  workspace: production
  app: support-agent

  spring-ai:
    enabled: true
    default-estimate: 1000
    estimate-unit: TOKENS
```

The starter auto-attaches both its non-streaming and streaming advisors to every `ChatClient` built from Spring Boot's auto-configured `ChatClient.Builder`.

It does not automatically gate:

- a manually constructed `ChatClient.Builder` that did not receive Spring Boot's customizers;
- raw provider SDK calls;
- tool callbacks, unless you explicitly wrap them with `CyclesToolGate`.

Wrapping the same call with both the Spring AI advisor and `@Cycles` creates two reservations. Choose one gate for each call path.

## Property reference

| Property | Type | Default | Behavior |
|---|---|---|---|
| `cycles.spring-ai.enabled` | Boolean | `true` | Master switch. When `false`, the Spring AI auto-configuration does not register its beans. |
| `cycles.spring-ai.default-estimate` | Long | `1000` | Pre-call reservation amount when prompt-derived estimation is disabled or unavailable. Must be non-negative; invalid values fail property binding at startup. |
| `cycles.spring-ai.estimate-unit` | String | `USD_MICROCENTS` | Unit for estimates and commits: `USD_MICROCENTS`, `TOKENS`, `CREDITS`, or `RISK_POINTS`. It must match the target budget ledger's unit. |
| `cycles.spring-ai.action-kind` | String | `llm.chat` | `action.kind` recorded on chat reservations. |
| `cycles.spring-ai.action-name` | String | `spring-ai-chat` | `action.name` recorded on chat reservations. |
| `cycles.spring-ai.tool-action-kind` | String | `tool.call` | `action.kind` used by `CyclesToolCallback`-wrapped tools. |
| `cycles.spring-ai.tool-action-name-prefix` | String | `spring-ai-tool:` | Prefix joined with the wrapped tool name, such as `spring-ai-tool:get_weather`. |
| `cycles.spring-ai.fail-open` | Boolean | `false` | When `true`, reservation transport/HTTP failures are logged and the model call proceeds, and a rejected commit is logged instead of thrown. Budget denials always throw `CyclesBudgetDeniedException` (for live `409` denials, from 0.4.1). |
| `cycles.spring-ai.input-cost-per-token` | Long | `0` | Cost per prompt token in `estimate-unit`. Must be non-negative. Used for actual-cost commits when the provider returns token breakdowns. |
| `cycles.spring-ai.output-cost-per-token` | Long | `0` | Cost per completion token in `estimate-unit`. Must be non-negative. Used for actual-cost commits when the provider returns token breakdowns. |
| `cycles.spring-ai.estimate-from-prompt` | Boolean | `false` | Derives the reservation from estimated prompt tokens when at least one token rate is positive. Falls back to `default-estimate` when derivation is unavailable or returns zero. |
| `cycles.spring-ai.token-estimator-encoding` | String | unset | Selects a jtokkit BPE encoding when jtokkit is present. Supported names: `cl100k_base`, `o200k_base`, `p50k_base`, `p50k_edit`, and `r50k_base`. |
| `cycles.spring-ai.emit-reservation-id-on-trace` | Boolean | `true` | Adds `cycles.reservation_id` as a high-cardinality trace value while the Cycles observation convention is in use, which is the default. |

Spring Boot relaxed binding also accepts uppercase environment-variable forms, for example:

```bash
CYCLES_SPRING_AI_ENABLED=true
CYCLES_SPRING_AI_DEFAULT_ESTIMATE=1000
CYCLES_SPRING_AI_ESTIMATE_UNIT=TOKENS
CYCLES_SPRING_AI_FAIL_OPEN=false
```

## Actual usage calculation

The advisor chooses the committed amount in this order:

1. With `estimate-unit=TOKENS`, it commits `Usage.getTotalTokens()` when the provider supplies it.
2. With either token rate configured, it commits `promptTokens × inputRate + completionTokens × outputRate`.
3. Otherwise, it commits `default-estimate`.

If step 2 applies but both prompt and completion token counts are missing, the advisor commits `default-estimate` instead of treating missing usage as zero. It can't recognize a provider module that reports missing usage as zeros; that commits zero. If only one breakdown is present, it charges the available side and treats the missing side as zero.

### USD microcents example

`USD_MICROCENTS` uses 100,000,000 units per US dollar. A model priced at $2.50 per million input tokens and $10.00 per million output tokens therefore uses rates of 250 and 1,000:

```yaml
cycles:
  spring-ai:
    estimate-unit: USD_MICROCENTS
    default-estimate: 125000
    input-cost-per-token: 250
    output-cost-per-token: 1000
```

Keep model prices in application configuration and update them when the provider's pricing changes. The starter does not fetch provider pricing.

## Prompt-derived reservation sizing

Enable prompt sizing only when at least one token rate is positive:

```yaml
cycles:
  spring-ai:
    estimate-from-prompt: true
    input-cost-per-token: 250
    output-cost-per-token: 1000
```

The default `CharsPerTokenEstimator` approximates prompt tokens as characters divided by four. It then multiplies the estimated input-token count by the sum of the input and output rates, assuming output length is comparable to input length.

For OpenAI-family BPE estimation, add jtokkit:

```xml
<dependency>
  <groupId>com.knuddels</groupId>
  <artifactId>jtokkit</artifactId>
  <version>1.1.0</version>
</dependency>
```

Then select an encoding:

```yaml
cycles:
  spring-ai:
    estimate-from-prompt: true
    token-estimator-encoding: o200k_base
```

The jtokkit dependency is optional and is not pulled transitively. If an encoding is configured without jtokkit on the classpath, startup logs a warning and the starter uses the characters-per-four estimator.

## Failure behavior

The default is fail closed:

```yaml
cycles:
  spring-ai:
    fail-open: false
```

| Failure | `fail-open=false` | `fail-open=true` |
|---|---|---|
| Budget denial: any live reserve `409` except `IDEMPOTENCY_MISMATCH` (`BUDGET_EXCEEDED`, `BUDGET_FROZEN`, `BUDGET_CLOSED`, `OVERDRAFT_LIMIT_EXCEEDED`, `DEBT_OUTSTANDING`, `TENANT_CLOSED`, an unknown code, or no body) or a `DENY` decision | Throws `CyclesBudgetDeniedException` | Throws `CyclesBudgetDeniedException` |
| Reservation transport or other non-2xx failure, including `409 IDEMPOTENCY_MISMATCH` | Fails the call | Logs and calls the model without a reservation |
| Malformed successful reservation response | Fails the call | Logs and calls the model without a reservation |
| Commit transport failure, `429`, `5xx`, `401`/`403`, or a retryable error code (`INTERNAL_ERROR`, `LIMIT_EXCEEDED`, or an unknown code) | Queues the commit for durable retry and returns the model result | Same |
| Commit finds the reservation expired (`410` / `RESERVATION_EXPIRED`) | Queues a `POST /v1/events` (`overage_policy=ALLOW_IF_AVAILABLE`) to record the spend and returns the model result; the event can still be rejected, for example `409 BUDGET_FROZEN` | Same |
| Commit finds the reservation already finalized, or an idempotency mismatch | Logs and returns the model result | Same |
| Commit gets any other status that is not `2xx`, `4xx`, `5xx` or a transport error, such as a bodyless `3xx` from a proxy or a `302` with `INVALID_REQUEST` (a `3xx` with an unreadable body gets code `UNKNOWN` and is retried; one with `RESERVATION_EXPIRED` takes the event row) | Logs a warning and returns the model result without retrying or releasing, so whether the commit applied is unknown. Check the reservation with `GET /v1/reservations/{id}` before recording the spend another way | Same |
| Commit rejected with any other `4xx` | Releases the reservation, then throws `IllegalStateException` after model execution | Releases the reservation, logs and returns the model result |
| Model call failure | Releases the reservation best-effort, then propagates the model error | Same |
| Stream error or cancellation | Releases the reservation best-effort | Same |

Before 0.4.1, a live `409` denial took the non-2xx row: with `fail-open=true` the call ran with no reservation, and with `fail-open=false` it threw `IllegalStateException`. From 0.4.2, which depends on `cycles-client-java-spring` 0.3.4, an error response whose body cannot be decoded as JSON (truncated, or replaced by a proxy) keeps its HTTP status and gets error code `UNKNOWN` (`RESERVATION_EXPIRED` for a `410`). A reserve `409` like that is a budget denial with reason code `UNKNOWN`. On commit, `UNKNOWN` is a retryable code, so an unreadable `4xx` other than `410`, including `401` and `403`, is retried durably rather than released, and an unreadable `410` is recorded through the event fallback. Starter 0.4.1 depends on client 0.3.3, which reports such a response as a transport error, so under `fail-open=true` an unreadable reserve `409` lets the call proceed; with 0.4.1, declare `cycles-client-java-spring` 0.3.4 in your build to get the 0.4.2 behaviour.

Release failures are logged and left for reservation TTL recovery. `fail-open` is an availability tradeoff, not an observe-only mode: when it allows a call after a Cycles failure, that call is not protected by a live reservation.

## Per-call subject routing

The default `PropertiesSubjectResolver` uses the underlying `cycles.tenant`, `cycles.workspace`, `cycles.app`, `cycles.workflow`, `cycles.agent`, and `cycles.toolset` values.

To attribute calls to your customers, provide a `SubjectResolver` bean. The Cycles server rejects a request whose tenant differs from the API key's tenant with `403 FORBIDDEN`, and the auto-configured client uses one key, so keep `tenant` at that key's tenant and put the customer in `workspace`. If each customer is its own Cycles tenant, every call needs that tenant's key; see [Multi-tenant SaaS with Cycles](/how-to/multi-tenant-saas-with-cycles).

```java
@Bean
SubjectResolver authenticatedSubjectResolver(CyclesProperties defaults) {
    return request -> {
        Authentication auth = SecurityContextHolder.getContext().getAuthentication();
        String customer = auth != null && auth.isAuthenticated()
                ? customerIdOf(auth)
                : defaults.getWorkspace();

        return Subject.builder()
                .tenant(defaults.getTenant())
                .workspace(customer)
                .app(defaults.getApp())
                .build();
    };
}
```

`customerIdOf` stands for your own lookup from the login to a stable customer ID. Don't use the login name itself: users of one customer would get separate workspaces, and the server rejects characters such as `@`. Spring Security reports an anonymous request as authenticated, so the lookup has to handle that case too.

The resolver runs on the thread that makes the call or subscribes to the stream, so the security context must be available there. It receives the current `ChatClientRequest` for chat calls. Tool-gating calls pass `null`, because Spring AI tool callbacks do not carry that request; custom resolvers must handle that path.

## Custom token estimator

A custom `PromptTokenEstimator` bean replaces both the characters-per-four and jtokkit defaults:

```java
@Bean
PromptTokenEstimator providerTokenEstimator(ProviderTokenizer tokenizer) {
    return request -> request.prompt().getInstructions().stream()
            .map(Message::getText)
            .filter(Objects::nonNull)
            .mapToLong(tokenizer::countTokens)
            .sum();
}
```

The custom estimator affects pre-call reservation sizing only. Actual commits still use the provider's `ChatResponse.Usage` when available.

## Tool gating

Tool gating is explicit:

```java
@Bean
ToolCallback getWeatherTool(CyclesToolGate gate, WeatherTool weatherTool) {
    ToolCallback raw = ToolCallbacks.from(weatherTool)[0];
    return gate.wrap(raw);
}
```

Only wrapped callbacks reserve and settle through Cycles. The tool gate uses `tool-action-kind` and `tool-action-name-prefix`, and commits the configured default estimate because Spring AI tool callbacks do not expose a standard actual-usage result to the gate.

If the tool internally calls an auto-configured `ChatClient`, that nested model call is separately gated by the chat advisor. A raw provider SDK or a hand-built `ChatClient` that bypasses the auto-configured builder is not.

## Trace correlation

`CyclesChatClientObservationConvention` adds these low-cardinality tags:

- `cycles.tenant`
- `cycles.workspace`
- `cycles.app`
- `cycles.action_kind`
- `cycles.action_name`

By default it also adds `cycles.reservation_id` as a high-cardinality value when the call holds a reservation.

The tenant, workspace and app tags come from the `cycles.*` properties, not from a custom `SubjectResolver`. If you route subjects per call, use the reservation ID to find the subject that was charged.

Spring AI's own high-cardinality values (advisor names, conversation ID and tool names) stay on the trace whenever Spring AI supplies them. From 0.3.0 to 0.4.3, the convention replaced them, even with `emit-reservation-id-on-trace=false`, so they appear again after an upgrade from those versions. If your tracing backend charges by unique tag values, or conversation IDs must not appear there, filter them with a Micrometer `ObservationFilter`.

The starter registers the convention as a bean, and Spring AI attaches it to the auto-configured `ChatClient.Builder`. An application with an `ObservationRegistry` therefore has these tags on its chat traces, including the tenant and the reservation ID, without any extra code. For a `ChatClient` you build yourself, pass the bean to the `ChatClient.builder(...)` overload that takes an observation convention.

To leave all Cycles tags off, provide your own primary convention:

```java
@Bean
@Primary
ChatClientObservationConvention chatClientObservationConvention() {
    return new DefaultChatClientObservationConvention();
}
```

Disable only the reservation ID when high-cardinality trace values are too expensive:

```yaml
cycles:
  spring-ai:
    emit-reservation-id-on-trace: false
```

## Auto-configuration conditions and overrides

The integration activates when all of these conditions hold:

- Spring AI `ChatClient` and `ChatClientCustomizer` are on the classpath;
- the underlying starter has created a `CyclesClient` bean;
- `cycles.spring-ai.enabled` is `true` or absent.

User-provided beans replace the defaults for:

- `SubjectResolver`
- `PromptTokenEstimator`
- `CyclesBudgetAdvisor`
- `CyclesBudgetStreamAdvisor`
- `CyclesToolGate`
- `CyclesChatClientObservationConvention`

To replace only advisor attachment while keeping other `ChatClientCustomizer` beans, provide a bean named `cyclesChatClientCustomizer`.

## Related

- [Integrating Cycles with Spring AI](/how-to/integrating-cycles-with-spring-ai) — installation and complete examples
- [Spring Client Configuration](/configuration/client-configuration-reference-for-cycles-spring-boot-starter) — underlying HTTP client, subject, timeout, and retry properties
- [Spring AI starter source](https://github.com/runcycles/cycles-spring-ai-starter)
