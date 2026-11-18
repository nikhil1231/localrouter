# LocalRouter project plan

Date: 12 November 2026  
Status: First Claude gateway implementation completed; live successful generation and later milestones remain pending.  
Working name: LocalRouter

## Implementation progress — 12 November 2026

- Implemented a Python/FastAPI service with SQLite state, local bearer authentication, model listing, text completions, SSE streaming, bounded queueing, deadlines, and subprocess cleanup.
- Implemented Claude native-session continuation, conversation affinity, exact history checks, interrupted-session recovery, idempotent response replay, and same-provider pre-output failover.
- Implemented quota-based new-chat placement and an explicit least-recently-used fallback when quota data is unknown. A live Claude Code 2.1.318 run exposed both quota windows through `rate_limit_info.unifiedWindows`; that actual event shape is now parsed and tested.
- Created local setup/doctor commands and a disabled second Claude profile. No credentials were copied. The existing default profile authenticates through a Claude Pro subscription; an isolated empty profile does not inherit that login.
- Verified 36 automated tests, lint/format checks, and real local HTTP health/authentication/model/validation endpoints. The temporary HTTP server was stopped afterward.
- The live generation attempt was rejected by the existing account's five-hour limit. Follow-up: the subscriptions belong to two organizations under the same email. Organization ID confirmed that the default profile had switched organizations. A live two-turn gateway test then succeeded (READY, followed by recalling orchid), verifying native continuation and account affinity. The short resumed prompt reported zero cached tokens; cache-hit benchmarking and simultaneous two-organization isolation remain unverified.
- Codex is configured as a disabled future provider and explicitly rejected by the API, not silently routed to Claude. Its adapter, provider migration, dashboard, retention/deletion, and service installation remain unimplemented.

Implementation details and startup instructions are in [README.md](README.md). The milestones below describe the full target; this progress section does not mark them all complete.

## Current API and network decisions — 12 November 2026

The user subsequently requested OpenRouter-compatible formatting and local-container-only use without API keys. This supersedes the earlier LAN deployment and mandatory-token defaults below. The running service now binds loopback and Docker's host bridge, checks actual peers against configured local-container networks, rejects browser-originated calls, and requires no API key. Token authentication remains optional. The LAN listener was removed.

The chat API now exposes `/api/v1` (with `/v1` retained), configured OpenRouter model IDs, text-part/developer-message input, OpenRouter completion/stream/error envelopes, and session IDs. Sampling parameters follow OpenRouter's default ignore-unsupported policy, with an explicit ignored-parameters header and strict errors when `provider.require_parameters` is true. Other unimplemented capabilities fail explicitly. This is supported text-chat wire compatibility, not full OpenRouter feature parity; see [COMPATIBILITY.md](COMPATIBILITY.md).

A live streamed response using `anthropic/claude-sonnet-5.5` succeeded from a local Docker container without Authorization. Both the default Docker bridge and the existing `edge` network could reach the service, and the former LAN address no longer accepted connections.

## Purpose

Build a locally hosted service with an OpenAI-compatible chat interface that generates responses by running authenticated Claude Code and Codex CLI sessions. The intended authentication path uses existing subscriptions rather than separately billed API keys.

Initial account inventory:

- Two Claude subscriptions in different organizations under the same email, represented as independent organization profiles: Claude A and Claude B.
- One Codex subscription.

The caller selects the provider and model through the API. LocalRouter selects an eligible account within that provider. It must never silently switch between Claude and Codex.

This document records the agreed direction and proposed implementation decisions. CLI capabilities, quota access, account isolation, and cache behaviour must be validated against the installed versions before implementation relies on them.

## Product behaviour

Clients configure a base URL such as `http://localhost:8787/v1` and a local access token. The gateway exposes a documented subset of a familiar chat API:

- `GET /v1/models`: configured model aliases, each with an explicit provider.
- `POST /v1/chat/completions`: text requests and optional streamed responses.
- Health and readiness endpoints for local operation.
- A later local dashboard for accounts, quota observations, request activity, and routing explanations.

Provider-qualified model aliases distinguish Claude from Codex. Exact model identifiers will be configured during implementation rather than hard-coded in this plan. An alias may resolve to a model within one provider; there is no implicit cross-provider `auto` route.

Unsupported options must produce clear validation errors. Do not advertise complete API compatibility or silently ignore generation settings that the CLI cannot honour.

The first release focuses on text, multi-turn conversations, streaming, cancellation, account selection, and quota visibility. Images, client-facing tool calling, embeddings, and additional API surfaces are deferred.

## Architecture

```mermaid
flowchart LR
    Client[Apps and scripts] --> API[Local API server]
    API --> Sessions[Conversation manager]
    Sessions --> Router[Account router]
    Router --> Claude[Claude CLI adapter]
    Router --> Codex[Codex CLI adapter]
    Claude --> A[Claude account A]
    Claude --> B[Claude account B]
    Codex --> C[Codex account]
    Claude --> Output[Response and stream adapter]
    Codex --> Output
    Output --> Client
    State[(Local SQLite state)] --- Sessions
    State --- Router
```

Responsibilities:

| Component | Responsibility |
| --- | --- |
| API server | Authentication, validation, response formatting, streaming, disconnect detection |
| Conversation manager | Stable conversation IDs, history validation, native session mappings, turn serialization |
| Account router | Provider and model eligibility, quota-aware placement, affinity, cooldowns, migration decisions |
| Provider adapters | CLI invocation, authentication checks, native session continuation, event and error translation |
| Process manager | Global concurrency, queue bounds, deadlines, cancellation, child-process cleanup |
| Usage collector | Quota observations, reset times, freshness, source, and missing-data handling |
| State store | Accounts, conversations, turns, request lifecycle, usage observations, routing decisions |
| Dashboard | Local visibility and account controls; added after the core service works |

Use one lightweight service process and SQLite initially. The initial implementation uses Python with FastAPI; avoid introducing infrastructure that is unnecessary for a single-machine service.

## Account authentication and isolation

Each subscription needs its own isolated CLI authentication and configuration context. Logging into one account must not replace another account's credentials or interfere with the user's normal CLI sessions.

Validate the actual isolation mechanism first, including configuration directories, operating-system credential stores, token refresh, and behaviour across service restarts. Separate configuration directories alone must not be assumed sufficient.

Use the CLIs' supported login and refresh mechanisms. Keep credentials out of application logs, request records, and source control. The gateway stores references to account profiles rather than duplicating tokens where avoidable.

Subscription authentication is a requirement. Detect conflicting API-key configuration and fail clearly rather than silently changing to API billing. Do not automatically enable paid overage or extra usage.

Claude's documented `--bare` mode skips subscription credentials, so it is not the planned execution mode. Validate alternative controls that disable customizations while preserving subscription login.

## Routing policy

### Provider choice

The request's model alias fixes the provider. Claude requests can use Claude A or B; Codex requests use the Codex subscription. If all eligible accounts for a provider are unavailable, return an appropriate error or queue within a bounded deadline. Never substitute the other provider.

An explicit provider change within a gateway conversation creates or resumes a session for the requested provider and supplies the necessary visible history. It does not transfer the previous provider's hidden reasoning or native internal state.

### New conversations

1. Filter accounts by provider, requested model, authentication health, and enabled status.
2. Exclude accounts with an applicable exhausted quota or active failure cooldown.
3. Compare normalized usage percentages across applicable windows, including model-specific limits if exposed.
4. Use the highest applicable usage percentage as an initial pressure score.
5. Account for in-flight work and stale observations so simultaneous requests do not all choose the same apparently idle account.
6. Choose the eligible account with the lowest pressure; use deterministic tie-breaking.

Example:

| Account | Short-window used | Weekly used | Pressure |
| --- | ---: | ---: | ---: |
| Claude A | 20% | 85% | 85% |
| Claude B | 50% | 40% | 50% |

Choose B for a new conversation. Percentage measures pressure relative to each plan; raw token totals are not equivalent across plans.

### Existing conversations

Keep an ongoing chat on its existing account and model while that account remains usable. Do not move it just because another account becomes slightly less used. This preserves session continuity and improves the opportunity for cache reuse.

Migration to another account of the same provider is allowed when the current account is exhausted, unavailable, or explicitly overridden. Reconstruct the required history in a new native session and budget for a cold cache. Record the migration and its reason.

Reset-aware scoring and configurable reserve thresholds are later refinements, after basic usage observations are reliable.

## Quota measurement

Quota visibility is an early feasibility milestone, not an assumed capability.

For every observation, retain:

- Account, provider, applicable model or scope, and quota window.
- Used percentage and reset time when available.
- Observation timestamp and source.
- Whether the value is provider-reported or estimated.

Claude documents subscription usage and reset fields in status-line data, but these can be absent and appear only after a response. This does not establish an always-current headless polling interface. Verify which supported signals the installed CLI exposes. Independently investigate the Codex equivalent.

Never treat unknown usage as zero. Expired observations become stale or unknown until refreshed. Local request logs cannot fully account for usage through other apps or CLI sessions on the same subscription.

If fresh percentages cannot be obtained, expose that limitation and use a conservative fallback such as sticky placement with round-robin for new chats and cooldowns after explicit limit responses. Do not claim precise least-used routing when only estimates are available.

Do not generate model requests solely to keep quota observations or caches warm. Avoid collecting quota through undocumented interfaces as an implicit dependency of the initial design.

## Conversation and session management

Maintain a stable gateway conversation ID with mappings to:

- Provider, model, account, and native CLI session ID.
- Stable system instructions and relevant generation configuration.
- Canonical visible conversation history and revision.
- Last committed turn, current request, and session health.

The conversation ID is a documented gateway extension, for example an `X-Conversation-ID` header returned and accepted by the service. Ordinary chat-completions requests do not inherently identify a conversation. Clients without this extension can use self-contained requests, with reduced session-reuse guarantees. Do not infer identity from a shared prompt alone.

For continuation:

1. Resolve and lock the conversation.
2. Validate that client-supplied history extends the stored revision exactly.
3. Resume the correct native session using an explicit ID.
4. Supply only the new turn to that session; do not duplicate the previous history.
5. Commit the completed turn and release the lock.

Claude supports `--resume <session-id>`; Codex supports `codex exec resume <session-id>`. Never use a global “most recent session” selector in a multi-chat server.

If earlier messages or system instructions change, create a branch or rebuild the session. Regeneration must branch before the previous answer. Serialize concurrent turns within one conversation; reject conflicting revisions rather than guessing their order.

After interruption or cancellation, reconcile native session state before reuse. A failed request may still have changed the CLI's transcript. Keep interrupted sessions marked explicitly rather than pretending the turn completed.

Store canonical history because migration and branching need it. Treat this as required conversation state, separate from optional diagnostic prompt logging. Provide retention and deletion controls; retention must include native CLI transcripts as well as gateway records.

## Caching strategy

Session persistence and provider prompt caching are separate:

- Session persistence restores conversation history.
- Prompt caching reuses computation for an unchanged prompt prefix on the provider's servers.

Claude Code handles prompt caching automatically. Anthropic currently documents a one-hour subscription cache lifetime refreshed by subsequent turns. Cache reuse still depends on prompt stability, timing, and configuration. Resume success is not proof of a cache hit, and a locally running process cannot guarantee server-side cache retention.

Design choices to improve cache reuse:

1. Pin ongoing conversations to the same account and model.
2. Continue native sessions instead of creating unrelated sessions for every turn.
3. Keep system prompts, tool definitions, model, and effort stable.
4. Put changing information in new messages rather than rewriting the beginning of the prompt.
5. Avoid unnecessary hooks, skills, MCP definitions, and workspace context.
6. Record cache-read and cache-write metrics where available, separately from quota consumption.
7. Measure short-gap continuation, process restart, long-gap continuation, and account migration.

Assume no portable cache across subscriptions or providers. Do not map API token prices or cached-token discounts directly onto subscription quota savings without evidence.

Compaction changes history and can invalidate cached prefixes. Let native session management handle its supported context limits initially; make any additional gateway summarization explicit because it can lose information. Preserve canonical visible history for replay and migration.

Start with bounded CLI processes and explicit session resume. Consider a small pool of active processes only if measurements show a useful latency or cache benefit within the machine's memory budget. Do not send artificial keep-alive turns.

## Streaming, errors, and retries

Translate CLI events into the advertised streaming format. Parse structured result and error events as well as process exit status; do not assume every stdout line is answer text.

Differentiate authentication failure, quota exhaustion, unsupported model or option, context overflow, queue timeout, process failure, and client cancellation.

Automatic same-provider failover may occur before response content is sent, provided the request is safe to retry. Once content has streamed, report interruption instead of stitching a second answer onto the first. Even a pre-stream retry can consume quota, so cap retries and record attempts.

Add request identifiers and idempotency handling so a retried client request cannot accidentally append the same turn twice. Do not promise exactly-once upstream execution after a process or network failure.

## Local operation and resource limits

- Bind to localhost by default and require a local access token.
- Use a dedicated working directory and disable built-in tools, MCP tools, hooks, and project customizations for the text gateway.
- Validate isolation against inherited user settings; disabling built-in tools alone does not disable MCP tools or hooks.
- Spawn processes with argument arrays and send prompt content through stdin rather than interpolating shell commands.
- Begin with a global concurrency limit of one CLI process, reflecting the shared 8 GB machine.
- Bound the queue, request size, execution time, and retained history.
- On disconnect or timeout, interrupt and reap the child process and its descendants using provider-appropriate shutdown behaviour.
- Shut down processes cleanly when the service exits.
- Use the project directory or `/tmp` for temporary data. Never use `/dev/shm` for caches, databases, builds, or tests.
- Keep routine logs to metadata; diagnostic prompt logging is opt-in.

## Dashboard scope

After the API and routing work, add a small local dashboard showing:

- Account authentication and availability.
- Quota percentages, reset times, data source, and freshness.
- Active and queued requests.
- Conversation-to-account assignments and migration reasons.
- Cache metrics where exposed and request latency.
- Account enable/disable controls and explicit account overrides.

The dashboard must distinguish unknown quota from unused quota and estimates from provider observations.

## Implementation milestones

### 1. Validate the CLI foundations

- Verify installed CLI versions and supported subscription authentication paths.
- Establish independent Claude A and B profiles without disturbing normal logins.
- Demonstrate one text response, structured events, streaming, explicit resume, and cancellation per provider.
- Investigate quota and cache signals without assuming undocumented capabilities.

Exit criteria: documented adapter capabilities, proven account isolation, and a clear quota collection strategy or explicitly limited fallback.

### 2. Build the single-account gateway

- Implement the local authenticated API, configured model aliases, and provider adapter interface.
- Connect one Claude account with text and streaming responses.
- Add bounded queueing, timeout, cancellation, cleanup, and normalized errors.
- Keep tools and customizations disabled.

Exit criteria: a compatible client completes text and streaming requests; cancellation leaves no orphan process; unsupported fields fail clearly.

### 3. Add durable conversations and caching visibility

- Add SQLite state, conversation IDs, explicit native-session mappings, and revision checks.
- Implement continuation without duplicate history, branching, request idempotency, and interrupted-session handling.
- Record available cache metrics and measure representative continuation scenarios.

Exit criteria: multi-turn chats preserve context, separate chats cannot cross-contaminate, conflicting turns are handled predictably, and cache observations are reported honestly.

### 4. Add the second Claude subscription and routing

- Add quota observations, freshness, new-chat placement, affinity, and cooldowns.
- Implement same-provider account migration and bounded retry behaviour.
- Explain routing decisions in request metadata or logs.

Exit criteria: new chats use the routing policy; active chats stay pinned; quota exhaustion can move a chat without duplicated or stitched responses.

### 5. Add the Codex adapter

- Integrate subscription authentication, event translation, explicit continuation, and cancellation.
- Register provider-qualified Codex models.
- Support caller-requested provider changes with history reconstruction.

Exit criteria: API selection controls the provider, no automatic cross-provider fallback occurs, and both adapters meet the advertised text-chat contract.

### 6. Add the dashboard and service packaging

- Add local account, quota, session, and request views.
- Package service startup, shutdown, configuration, retention, and troubleshooting.
- Measure memory usage and decide whether concurrency or active-session pooling should change.

Exit criteria: predictable startup and shutdown, clear account state, bounded resource consumption, and usable documentation.

## Validation approach

Use targeted adapter fixtures for event parsing and routing tests for meaningful edge cases. Use a small, deliberate set of live subscription requests to verify authentication, streaming, continuation, quota visibility, and cancellation.

Important scenarios include stale or absent quota data, different model eligibility, both Claude accounts exhausted, authentication refresh, duplicate requests, edited history, simultaneous turns, interrupted sessions, client disconnects, and a process failing after partial output.

Measure cache behaviour instead of asserting universal cache hits. Run tests sequentially where resource-heavy, use disk-backed temporary directories, and stop all test processes afterward.

## Remaining decisions and uncertainties

- Exact model aliases and supported request fields.
- Reliable quota access for each installed CLI and account type.
- Verified account isolation and credential-refresh behaviour.
- Whether process reuse materially improves latency or cache reuse over explicit resume.
- Queue deadlines, reserve thresholds, and retention defaults.
- Handling of provider-specific context limits and compaction during migration.
- Implementation language, HTTP library, and service packaging.

These are implementation choices or validation tasks, not requests to change the agreed provider-selection and conversation-affinity policies.

## Sources consulted during planning

- [Claude Code programmatic execution and session continuation](https://code.claude.com/docs/en/headless)
- [Claude Code CLI reference](https://code.claude.com/docs/en/cli-reference)
- [Claude Code status-line usage and reset fields](https://code.claude.com/docs/en/statusline)
- [Anthropic explanation of session efficiency and prompt caching](https://claude.com/resources/articles/maximizing-the-value-of-your-claude-code-sessions)
- [Codex non-interactive execution and session continuation](https://learn.chatgpt.com/docs/non-interactive-mode)

Documentation describes capabilities at planning time. Verify version-sensitive flags and behaviour before building against them.

### Organization identity clarification

The two Claude subscriptions share an email address but have different organization IDs. Compare organization IDs, not email alone, when identifying the active subscription. The default CLI login has switched to the second organization; two independent profiles are still needed to keep both organizations available simultaneously. Routing state and native sessions must be scoped to organization identity, and changes to the organization selected in an existing profile need detection before reusing its quota observations or sessions. This identity-change guard remains an implementation task.
