# LocalRouter guide

The detailed reference: every request feature, how routing and reserves behave, the native CLI
bridges, operations endpoints and the dashboard. For the overview and quick start see the
[README](../README.md); for the exact OpenRouter contract see [COMPATIBILITY.md](../COMPATIBILITY.md).

- [Requests](#request-example): models, streaming, reasoning effort, web search, structured output
- [Conversations and caching](#conversations-and-caching) and [priority reserves and routing](#priority-reserves-and-routing-preferences)
- [Native CLI bridges](#native-claude-cli-bridge) for agents that need the CLIs' own tools
- [Operations](#operations), [usage telemetry](#usage-telemetry) and the [dashboard](#dashboard)

## Request example

```bash
curl --fail-with-body http://127.0.0.1:8787/api/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "anthropic/claude-sonnet-5.5",
    "messages": [{"role":"user","content":"Explain prompt caching in two sentences."}],
    "stream": false
  }'
```

`GET /api/v1/models` (also `/v1/models`) and the live guide list the full catalog. On startup and
every five minutes, LocalRouter queries each enabled account: Claude's SDK initialization model
list, Codex app-server's paginated `model/list` (including hidden entries), and `agy models`.
Discovery makes no inference calls and runs one CLI at a time. Newly discovered models are also
accepted by chat completions and routed to an account that advertised them. Claude's resolved
names become OpenRouter IDs, e.g. `claude-haiku-5-5` becomes `anthropic/claude-haiku-5.5`.

The `[[models]]` entries in TOML remain as explicit aliases, metadata overrides and startup
fallbacks; they are merged with discovery, rather than restricting it. Configured IDs and defaults
keep their existing meaning. A failed or empty lookup retains that account's last successful list
for the lifetime of the process, or just the configured entries before its first success. Other
accounts continue refreshing. Set `discover_models = false` to use only the configured list, or
change `model_refresh_interval` (seconds, default `300`). The service never substitutes a different
model for a requested ID.

Set `stream: true` for SSE. Like OpenRouter, every successful stream ends with a usage chunk containing `choices[0]`, then `data: [DONE]`. Errors use a numeric HTTP `error.code`; a mid-stream error also includes a choice with `finish_reason: "error"`.

Common generation parameters such as `temperature`, `top_p`, `max_tokens`, and `stop` are accepted but **not applied**, because the CLI does not expose them. `X-LocalRouter-Ignored-Parameters` names these fields. This follows OpenRouter's default unsupported-parameter policy; set `provider.require_parameters: true` to receive an error instead. LocalRouter's own request/output limits still apply. Tool calls and images fail explicitly.

### Reasoning effort

`reasoning: {"effort": ...}` (OpenRouter) or `reasoning_effort` (OpenAI) sets how hard Claude and Codex think. Values are `low`, `medium`, `high`, `xhigh` and `max`; `none` and `minimal` run as `low`, the floor of both CLIs. Claude gets `--effort`, Codex `-c model_reasoning_effort=...`. If both fields are sent they must agree. A Codex model that rejects a level returns 400 `effort_unsupported`. agy has no effort setting (its model IDs carry it, such as `gemini-3.8-flash-high`), so there the field is ignored and listed in `X-LocalRouter-Ignored-Parameters`. `reasoning.max_tokens` and `reasoning.enabled` have no CLI equivalent and are ignored the same way. Omitting effort leaves each CLI on its default. Changing effort between turns of one Claude conversation may cost some prompt-cache hits.

### Web search

Send `plugins: [{"id": "web"}]` or append `:online` to the model ID, as on OpenRouter. Other plugin options (`max_results`, `engine`, `search_prompt`) are accepted and have no effect. Supported on Claude and Codex; agy returns 400, and so does a web search in exec mode.

- Claude gets only its `WebSearch` tool, which runs on Anthropic's servers. `WebFetch` stays off because it downloads pages from this machine, so a prompt-injected page could aim it at internal services. Everything else (Bash, files, MCP) stays off and the isolation check still fails a run that reports any other tool.
- Codex gets `web_search=live` (OpenAI's servers). The shell and other tools stay off, and the sandbox stays read-only.
- Only the final answer reaches the client. Claude's "let me look that up" narration before a search is held back, so with web search Claude's answer arrives as one chunk at the end rather than as token deltas. Sources are cited inline in the text; OpenRouter's `annotations` (`url_citation`) are not produced.
- Searches make requests slower and use more of the subscription quota. Search results are untrusted text in the model's context; with no tool able to act on them, the effect is limited to the answer itself.

### Structured output

`response_format` takes OpenAI's `{"type": "json_object"}` or `{"type": "json_schema", "json_schema": {"name", "schema", "strict", "description"}}`, so the OpenAI SDK's `client.chat.completions.parse(..., response_format=MyPydanticModel)` works unchanged. `message.content` is the answer as a JSON string. How each provider is constrained:

| Provider | `json_schema` | `json_object` |
| --- | --- | --- |
| Claude | Native `--json-schema` (the CLI's synthetic `StructuredOutput` tool, the only tool the isolation check allows) | Asked for in the system prompt (the native tool returns `{}` for a bare object schema) |
| Codex | Native `--output-schema` when the schema is in OpenAI's strict subset (root object; every object sets `additionalProperties: false` and requires all its properties); otherwise prompted | Prompted |
| agy | Prompted (agy's own `--json-schema` makes Gemini reach for tools and return nothing) | Prompted |

Whatever the route, the gateway validates the final answer against the schema (`jsonschema`, honouring `$schema`, default draft 2020-12) before returning it. A Markdown code fence around the JSON is tolerated. A non-conforming answer gets one correction turn, replayed statelessly; if that fails too the request returns 502 `invalid_structured_output`. `strict` is accepted and needs no special handling, since nothing unvalidated is returned. Streaming works, but the answer arrives as one chunk after validation. An invalid `response_format` returns 400 with the reason. `GET /api/v1/models` lists `response_format` and `structured_outputs` in `supported_parameters`, plus `reasoning` and `reasoning_effort` for Claude and Codex models.

## Conversations and caching

For native session reuse, supply the standard optional `session_id` field and send the complete visible history on each request, followed by one new user turn. The gateway maps that ID to a native session, verifies the history, and forwards only the new turn. An optional `X-Conversation-ID` extension is also supported, but is not required for basic OpenRouter-compatible requests.

Without a session identifier, each request starts a self-contained session using its supplied transcript. This works without custom client changes, but does not guarantee native-session cache reuse. Edited histories need a new session identifier; a history conflict on an existing session returns 409. Imported histories are passed as a labelled transcript because the CLI text interface cannot import arbitrary provider-native assistant turns.

`Idempotency-Key` optionally identifies a logical request. Identical retries replay the saved response without generating again. Different content with the same key, or an interrupted prior request, returns 409. Interrupted native sessions are marked dirty; the next valid turn reconstructs the last committed history. Concurrent turns on one conversation are rejected.

New chats use the lowest observed quota pressure when both five-hour and weekly readings are fresh for all eligible accounts. Otherwise they use the least recently used eligible account, with an explicit unknown-quota routing reason. Existing chats remain pinned while the account is available. Known exhausted windows remain blocked until reset. Failover stays within the requested provider and occurs only before text is produced; `provider.allow_fallbacks: false` disables retries.

### Priority reserves and routing preferences

An optional LocalRouter extension, `"priority": true`, allows a request to use reserved allowance.
Omitting it (or sending `false`) means normal priority; other types are rejected. Existing callers
need no request changes. By default the final **10% of both the five-hour and weekly windows** is
reserved: normal requests cannot start on an account when either observation is at least 90% used.
Both priorities share allowance below that threshold, and priority requests prefer accounts outside
the reserve before using reserved ones. Neither priority may use a known exhausted account.
Priority is per request, does not change execution queue ordering, and never interrupts running work.

A reserve or exhausted reading blocks until its window resets, but usage can drop earlier (a manual
reset), and a blocked account gets no traffic that would show it. So when a request is refused on a
blocking reading older than `quota_recheck_after` (default 900 s), the router sends its own minimal
request ("Reply with OK." on the provider's Haiku model) to that account to refresh the reading. A
caller's request is never used for this. There is at most one check per account per interval, and
only while requests are being refused. Checks are counted in usage as the
`localrouter-quota-check` project.

The dashboard's `/routing` page offers balanced (the existing maximum-of-two-windows score),
five-hour, weekly, custom weighted balance, and least-recently-used modes. Reserve percentages are
independently adjustable for each window, or protection can be disabled. Account eligibility is
checked before ranking; changing ranking never bypasses reserves, exhaustion or cooldowns.
Conversation affinity applies within the preferred eligible allowance group, so an existing chat
may move to a different account when its old account enters the reserve. This reconstructs the
visible history and may lose native cache benefits.

If no account is eligible, requests receive 503 rather than waiting for a quota reset.
`error.metadata.error_type` distinguishes `quota_reserved`, `quota_unknown` (strict unknown-quota
policy), and `accounts_unavailable`; reset/cooldown observations supply `Retry-After` where known.
If an account's CLI login has expired, its entry comes first in the error message, starting
`LOGIN REQUIRED` and giving the command to log in again, and `error.metadata.login_required` lists the
account ids. The `error_type` is unchanged, so clients and fallbacks behave as before.
The existing explicitly requested `auto_fallback`/`fallback_to_codex` option also applies when the
Claude reserve blocks a request, subject to the same policy on the fallback provider.

Missing or stale readings are allowed by default, with least-recently-used placement when any
eligible account lacks either fresh window. The strict option blocks normal requests with incomplete
readings; priority requests remain allowed. Known reserve crossings, like known exhaustion, remain
effective until reset or a newer observation even when stale. There is no background quota polling:
strict mode can require a manual observation or priority request to obtain fresh readings. Codex and
agy currently report no quota percentages, so strict mode blocks their normal requests too.

The reserve is an admission rule based on observed percentages, not an exact quota reservation.
An admitted request can cross its threshold, concurrent/external usage can change readings, and
expired readings do not prove how much of a new window has already been used. Checks run when
execution starts, on failover, and before a structured-output correction turn. Already completed
idempotent responses replay without consuming quota; changing priority does not change the logical
generation or its idempotency fingerprint.

The native CLI bridge accepts `LOCALROUTER_PRIORITY=true` (also `1`; `false`/`0` are normal),
including `localrouter-exec`. Explicit account selection cannot bypass the reserve. CLI admission
is checked when a process starts; later turns within a persistent process do not get another check.

`GET /admin/routing` returns the effective policy, configuration defaults and configured providers.
`PUT /admin/routing` saves a validated policy in Postgres; it applies to subsequent selections without
restart and survives restarts. `POST /admin/routing/preview` accepts `provider` and an optional draft
`policy`, returning account eligibility, quota freshness, scores, and rankings for both priorities
without saving, touching last-use timestamps, or calling a model. These endpoints use the existing
private API access controls. Dashboard controls proxy these endpoints without exposing inference or
account profile paths. Reset to defaults edits the draft; **Save settings** applies it.

Optional TOML defaults (database settings override these after a dashboard save):

```toml
[routing]
reserve_enabled = true
five_hour_reserve = 10
seven_day_reserve = 10
mode = "balanced" # five_hour, weekly, custom, least_recently_used
five_hour_weight = 0.5 # custom mode: 0 = weekly only; 1 = five-hour only
unknown_quota = "allow" # or block_normal
```

Claude's `rate_limit_event.rate_limit_info.unifiedWindows` supplies observed quota data. Data may be missing or stale after usage elsewhere. There is no background model polling. Claude owns prompt caching; session continuation and affinity improve reuse opportunities but cannot guarantee a cache hit. Usage reports cached input tokens separately from total input, and does not equate token counts to subscription quota percentages.

## Native Claude CLI bridge

`bin/localrouter-claude` is a stdlib-only host executable; it does not require the service's
virtualenv. Use it wherever a caller would launch `claude`:

```bash
LOCALROUTER_PROJECT=my-agent /path/to/localrouter/bin/localrouter-claude \
  -p 'Say hello' --model sonnet --output-format json
```

All Claude arguments are forwarded unchanged to `~/.local/bin/claude` (override with
`LOCALROUTER_CLAUDE_BINARY`). The working directory, stdin, stderr, native stdout and exit code
are preserved. The bridge chooses `CLAUDE_CONFIG_DIR` through the running service and removes
inherited API keys, OAuth overrides and alternative-provider settings. `LOCALROUTER_URL` defaults
to `http://127.0.0.1:8787`; `LOCALROUTER_TOKEN` supports token-authenticated services.

`LOCALROUTER_ACCOUNT` optionally selects an enabled account ID for a new conversation (`auto`
is the default). A resumed conversation cannot change accounts. `LOCALROUTER_SELECTION_FILE`
optionally receives a private JSON file with the selected account ID and routing reason, or a
startup error. Native stdout stays unchanged; the metadata contains no credentials or profile paths.

Configure each account's `cli_config_dir` as its **host** profile path when the service runs in
Docker; `config_dir` remains the service/container path. These must refer to the same login.
`GET /cli/accounts` exposes paths, never credentials. `POST /cli/runs` selects an account;
`/cli/runs/{id}/result`, `/quota` and `/close` record metadata only. These routes use the same
access controls as the chat API.

Native JSON results are counted per turn, including multiple turns in a persistent stream-json
process. Quota observations come from stream-json rate-limit events. Plain-text/interactive output
passes through but has no token telemetry. Headless resume requires an explicit UUID, rather than
`--continue` or a session picker. Sessions and forks remain pinned to their original profile;
legacy sessions are found under the host profiles' `projects/*/<uuid>.jsonl`. An unavailable
session account fails explicitly. The bridge never replays tool-using turns on another account.

Processes remain owned and limited by their caller; they do not consume the chat API's process
semaphore or inherit its three-minute timeout. Its cancellation stops the entire process group, including MCP children. No prompt,
response or tool output goes to the control plane. Failed telemetry delivery is queued privately
under `~/.local/state/localrouter/reports` (override `LOCALROUTER_REPORT_DIR`) and replayed on the
next invocation; result sequence numbers prevent duplicate accounting.

For isolated commands, `bin/localrouter-exec --project my-agent --model opus --credential-copy DIR
--minimum-ttl SECONDS -- docker run ... claude ...` selects centrally, copies only an access
credential into DIR and observes the command's JSON stdout. Profiles with tokens expiring before
the minimum TTL are excluded. Refresh credentials never enter the isolated container. The host wrapper makes all LocalRouter
requests, so the container needs no network access to LocalRouter.


### Native Codex host bridge

`bin/localrouter-codex exec --json ...` selects a Codex subscription through the same host control
plane and forwards the native arguments, stdin, output, working directory and exit status. Configure
the Codex account's `cli_config_dir` with its host profile path, just as for Claude. Subscription
authentication uses `CODEX_HOME`; inherited OpenAI API keys and Codex provider overrides are removed.
`LOCALROUTER_CODEX_BINARY` can override the executable. Account selection, priority reserves,
private selection metadata, durable usage reports and cancellation work as on the Claude bridge.
Codex's native turn usage separates cached input from uncached input; prompts and tool data never
go to the control plane. Explicit `exec resume SESSION_UUID --json ...` remains pinned to its provider
and account; the bridge does not copy native sessions between providers.

The caller owns the host process's tool, MCP and sandbox settings. The HTTP text and exec
interfaces remain unchanged.

## Operations

| Endpoint | Purpose |
| --- | --- |
| `GET /healthz` | Process liveness |
| `GET /readyz` | Configuration readiness; subscription login is checked per request |
| `GET /admin/accounts` | Quota observations, freshness, source, and account state |
| `PUT /admin/accounts/{id}/quota` | Manual observation with `window`, `used_percentage`, and future Unix `resets_at` |
| `GET /admin/conversations/{id}` | Canonical history and interrupted-session status |
| `GET /admin/usage` | Token usage per project; see below |

### Usage telemetry

Every finished request adds its token counts to an hourly bucket keyed by project, model and
account, so the table grows with the number of callers rather than requests. Hourly buckets older
than `usage_hourly_days` (default 14) are folded into daily buckets, which are dropped after
`usage_retention_days` (default 730; 0 keeps them). No prompt or response text is recorded.

The project is the first of: an `X-LocalRouter-Project` header, OpenRouter's `X-Title` app header,
or the Docker container name of the caller (reverse DNS on its Docker network). Loopback and
bridge-gateway callers count as `host`; anything else unresolvable is recorded by IP address.

Query parameters: `days` (default 7), `by` (any of `project,model,account`; default `project`),
`granularity` (`hour` or `day`; omit for totals), `project` (filter), and `format=table` for a
plain-text table. Columns are `requests`, `errors`, `input` (uncached), `cache_read`,
`cache_write`, `output`, `prompt_tokens`, `total_tokens` and `duration_ms`. Past the hourly
window, hourly views show each day's total at midnight UTC.

```bash
curl -s '127.0.0.1:8787/admin/usage?days=30&format=table'
curl -s '127.0.0.1:8787/admin/usage?by=project,model&granularity=day&format=table'
```

Routing details are in `X-Conversation-ID`, `X-Account-ID`, and `X-Routing-Reason` response headers rather than a custom JSON body field.

One worker and one CLI process run by default. `concurrency` caps running requests overall and `app_concurrency` caps them per calling app (the project name from `X-LocalRouter-Project`, `X-Title`, or the container name), so one app with a lot to do cannot take every slot; an app over its cap waits behind its own requests, not in front of other apps. `max_queue` is how many requests each app may have waiting. Queue size, execution time, body size, and output size are bounded. Cancellation and disconnects terminate the process group. Safe/restricted mode disables tools and customizations, and the adapter verifies subscription authentication. It removes inherited API keys and provider overrides from the child environment. Prompts go over stdin, not through shell interpolation.

The gateway does not enable paid overage; it stops if the CLI reports overage use. This is detection after an event, not a guarantee against charges if extra usage was already enabled on the account.

Postgres stores canonical history and idempotent responses. Claude stores its native transcripts in the account directory. Diagnostic prompt logging is not enabled, but conversation state is plaintext on disk under private filesystem permissions. Automatic retention/deletion is not yet implemented. Never delete your whole default `~/.claude` directory to clean this project. Temporary data and tests use disk, never `/dev/shm`.

## Dashboard

The dashboard (`localrouter dashboard`) runs either behind Cloudflare Access or, with `--local`,
with no sign-in on loopback only. It includes token and request trends, cache efficiency,
project/model/account filters, subscription allowance observations, a sortable ledger, CSV export,
and light/dark themes. The **Routing & priority** page controls reserves and account selection with
a preview of normal and priority requests. It refreshes once a minute while visible. Unknown and
stale quota readings are labelled explicitly; token counts do not imply a subscription quota percentage.

In Docker it runs as its own `dashboard` service: a
separate origin with no account/data mounts, database credentials or published host port. It reads
usage from `/admin/dashboard` and proxies only the fixed `/admin/routing` control endpoints.
Routing writes require a dashboard header and same-origin browser requests. Behind Access, every
page, asset and data request validates the Access JWT's RS256 signature, issuer, lifetime and
application audience; in `--local` mode only loopback clients are answered. The inference API and its existing local/browser boundary are unchanged.

Configuration is through `DASHBOARD_ACCESS_TEAM`, `DASHBOARD_ACCESS_AUD`, and
`DASHBOARD_ROUTER_URL` (default `http://127.0.0.1:8787`). `LOCALROUTER_TOKEN` supports a source in
token-authenticated mode. Without Access settings the dashboard refuses to start unless `--local`
is given. `DASHBOARD_EXTRA_SCRIPT` optionally adds one https widget script (allowed in the CSP),
`DASHBOARD_TOUCH_ICON` overrides the home-screen icon URL, and
`DASHBOARD_UPDATE_DIR` enables an Update button that asks a host-side watcher to redeploy. All assets,
including Chart.js 4.6.1 (MIT), are self-hosted; no external scripts, fonts or analytics are loaded.

Charts use complete UTC buckets and the current partial bucket: hourly for the 24-hour view,
daily for longer periods. The first and last buckets can overlap the requested boundary. All-time
starts at the earliest recorded bucket. Ledger values are exact aggregates; compact chart labels
can be inspected via tooltips or exported as CSV. Cache hit rate is cache-read input divided by
all input (uncached + cache read + cache write). Input:output ratio divides all input by output
and displays input tokens per output token. Mean duration uses the recorded aggregate duration.
The ledger's Total input column includes uncached input, cache reads and cache writes.
Charts show those three input components separately, so they are counted only once.
