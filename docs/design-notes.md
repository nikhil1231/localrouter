# Design notes

The decisions that shape LocalRouter, why each was made, and what it costs. They are written as
short decision records: the context, the decision, and the trade-off.

## 1. Drive the official CLIs instead of reusing their tokens

**Context.** Claude Code, Codex and Antigravity subscriptions are only meant to be used through
their own clients. Third-party tools that lift the OAuth token and call the model APIs directly
break the providers' terms, and the providers block them on the server side.

**Decision.** Every generation runs the unmodified, published CLI binary as a subprocess (`claude
-p`, `codex exec`, `agy` headless) against a CLI profile the user signed in to. LocalRouter never
reads, copies or replays a credential, with one exception: the opt-in `localrouter-exec` bridge
can copy a short-lived *access* token into a sandbox. Refresh tokens never leave home.

**Trade-off.** Each request costs a process start (about 150 to 270 MB each), and only what the CLIs
expose is available. There are no sampling parameters and no client tool calls. Those gaps are
reported explicitly (see 6), never papered over.

## 2. The model ID fixes the provider, and the router picks only the account

**Context.** OpenRouter-style clients name a model. A gateway that silently answered a Claude request
with GPT would be dishonest and hard to debug.

**Decision.** `anthropic/...`, `codex/...` and `agy/...` IDs pin the provider. Routing chooses among
*accounts* of that provider only. There is no implicit cross-provider fallback. The one exception is
an explicit opt-in request field.

## 3. Route on observed quota pressure, and say when it is unknown

**Context.** Subscriptions have rolling five-hour and weekly windows. Claude reports usage in
`rate_limit_event`s after each run. Codex and Antigravity report none.

**Decision.** Each account's pressure is the *higher* of its two window percentages (the window that
will run out first). New conversations go to the lowest pressure. If any candidate lacks a fresh
reading, the router falls back to least-recently-used and records *why* in an
`X-Routing-Reason` header (`least_recently_used_quota_unknown`). Unknown usage is never treated as
zero, and token counts are never converted into fake quota percentages.

**Trade-off.** Readings arrive only after traffic, so they can be stale. Every routing decision
carries its reason, and the dashboard labels stale and unknown readings explicitly.

## 4. Priority reserves: protect the last slice of each window

**Context.** A background job can drain a subscription and leave nothing for an urgent request.

**Decision.** By default the last 10% of both windows is reserved. Normal requests cannot *start*
on an account past that line. Requests marked `"priority": true` can, but they prefer accounts
outside the reserve first. Exhausted windows stay blocked until reset. The policy is editable live
from the dashboard, and a preview endpoint shows the resulting ranking without saving anything or
calling a model.

**Trade-off.** It is an admission rule on observed percentages, not an exact reservation: an
admitted request can cross the line. That limitation is documented rather than hidden.

## 5. Refresh a blocking reading with the router's own request, never a caller's

**Context.** A blocked account gets no traffic, so a stale "90% used" reading could block it long
after a manual reset.

**Decision.** When a request is refused on a blocking reading older than `quota_recheck_after`,
the router sends its own minimal probe ("Reply with OK." on the cheapest model) to that account.
It runs at most once per account per interval and only while requests are being refused, and it is
counted in usage under its own project name. A caller's prompt is never used to test an account.

## 6. Match OpenRouter's wire contract exactly where it can, and refuse loudly where it can't

**Decision.** The completion and stream envelopes, error shapes, `session_id`, `:online` web search,
`reasoning` effort and `response_format` follow OpenRouter. Sampling parameters the CLIs cannot honour
follow OpenRouter's own *ignore-unsupported* policy, and the ignored fields are named in an
`X-LocalRouter-Ignored-Parameters` header. `provider.require_parameters: true` turns them into
errors. Tool calls and images fail with an explicit 400. The full contract is in
[COMPATIBILITY.md](../COMPATIBILITY.md).

## 7. Structured output is validated by the gateway, whatever the provider does

**Context.** Claude has a native schema mode, Codex only accepts a strict subset of JSON Schema, and
Antigravity's own schema flag makes Gemini reach for tools and return nothing.

**Decision.** Each provider gets the strongest constraint it supports, native or prompted, and then
the gateway validates the final answer with `jsonschema`. A non-conforming answer gets exactly one
correction turn, then a 502 `invalid_structured_output`. Nothing unvalidated is ever returned, so
`strict` needs no special casing.

## 8. Conversations stay pinned, and failover happens only before the first token

**Decision.** A conversation (`session_id`) maps to one native CLI session on one account. The
gateway verifies that each request's history extends the stored one exactly, then forwards only the
new turn, which preserves the provider's prompt cache. If the account fails *before any text is
produced*, the request moves to another account of the same provider and the visible history is
replayed. Once text has streamed, an interruption is reported rather than stitching two answers
together. `Idempotency-Key` makes retries replay the saved response instead of generating twice.

## 9. Fair admission per calling app

**Decision.** A global `concurrency` cap bounds CLI processes on a shared machine. A per-app cap
(`app_concurrency`) and per-app queues stop one busy caller from taking every slot. An app over its
cap waits behind its own requests, not in front of other apps. Apps are identified by an explicit
header, OpenRouter's `X-Title`, or the calling container's name.

## 10. Containment: the chat API runs the CLIs with no hands

**Decision.** For the HTTP chat API, Claude runs with tools and MCP off. `WebSearch` is the only
exception, and only when a request asks for it. `WebFetch` stays off because it would fetch from
this machine's network. A run that reports any other tool fails the isolation check. Codex runs
ephemeral, read-only, ignoring user config. Inherited API keys and provider overrides are stripped
from the child environment, so a stray `ANTHROPIC_API_KEY` can never silently move usage to
pay-per-token billing. Prompts go over stdin, never through a shell.

**Known gap.** Antigravity's file-reading tools cannot be disabled in headless mode, which is one
reason (with its terms, see the README) that the agy provider is experimental and off by default.

## 11. A network boundary that does not trust headers

**Decision.** In token-free `local` mode, the server will only *bind* loopback or explicitly listed
private container networks (wildcard binds are refused). It checks the real TCP peer address, never
`X-Forwarded-For`. It rejects any request that carries browser `Origin`/`Sec-Fetch-*` headers, which
closes off CSRF and DNS-rebinding attacks from a web page the user happens to have open. Anything
wider requires `auth_mode = "token"`.

## 12. The dashboard is a separate origin with nothing worth stealing

**Decision.** The dashboard is its own process (and container) with no account mounts, no database
credentials and no published port. It reads aggregates from one read-only endpoint and proxies
exactly three routing-control routes. Writes need a custom header and a same-origin `Origin`.
Behind Cloudflare Access, every request's JWT is verified (RS256, issuer, audience, lifetime). In
`--local` mode only loopback clients are answered. All assets are self-hosted under a strict CSP.

## 13. Telemetry counts tokens, never text

**Decision.** Each finished request adds to an hourly bucket keyed by (app, model, account), and the
buckets fold into daily ones after two weeks. The table grows with the number of callers, not
requests. No prompt or response text is recorded in telemetry.

## 14. Native CLI bridges: select centrally, execute locally

**Context.** Some agents need the CLIs' real tools, MCP servers and permissions, which an HTTP text
API cannot provide.

**Decision.** `localrouter-claude` and `localrouter-codex` are drop-in replacements for `claude` and
`codex`. They ask the service which subscription to use (with the same reserves and pinning), run
the native CLI locally with that profile, and pass stdout, stdin, exit code and working directory
through unchanged. Only usage metadata goes back to the service, never prompts or tool output. If
the service is unreachable when a report is due, the report is queued on disk and replayed with
sequence numbers, so nothing is counted twice.

## 15. Discover models rather than hard-coding them

**Decision.** Every few minutes each enabled account is asked which models it can serve (Claude's
SDK initialization list, Codex app-server's `model/list`, `agy models`), one CLI at a time and
without inference calls. Discovered models are routed only to accounts that advertised them. A
failed lookup keeps the last good list. Configured `[[models]]` remain as stable aliases.

## 16. State in Postgres, through a sqlite3-shaped adapter

LocalRouter started on SQLite and moved to Postgres so that several services on one host could
share a managed database. The move went through a small `sqlite3`-compatible wrapper (`sqlpg.py`),
so the store's queries barely changed. Tests run against a fresh, throwaway database each.
