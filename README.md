<div align="center">

<img src="src/localrouter/web/icon.svg" width="72" height="72" alt="" />

# LocalRouter

**One OpenRouter-compatible API over the Claude Code, Codex and Antigravity subscriptions you
already pay for: quota-aware, multi-account and fully self-hosted.**

[![CI](https://github.com/nikhil1231/localrouter/actions/workflows/ci.yml/badge.svg)](https://github.com/nikhil1231/localrouter/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776ab)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688)

[**Live dashboard demo →**](https://nikhil1231.github.io/localrouter/) ·
[Design notes](docs/design-notes.md) · [Guide](docs/guide.md) · [Compatibility](COMPATIBILITY.md)

<img src="docs/images/dashboard-light.png" alt="The LocalRouter usage dashboard: token totals, cache hit rate, daily activity and per-subscription quota" width="900" />

</div>

---

You have a Claude subscription, maybe a ChatGPT plan too, and a pile of scripts, bots and agents that
want an LLM. LocalRouter puts all of those subscriptions behind **one OpenAI/OpenRouter-style
endpoint** on your machine. Point any OpenAI SDK at it, change the model name, and your own tools
run on the plans you already pay for, with no per-call API bill.

It does this **without touching credentials**. Every request runs the official, unmodified CLI
(`claude -p`, `codex exec`) under a profile you signed in to yourself. Around that it adds what a
pile of shell scripts can't: quota-aware routing across accounts, priority reserves, conversation
pinning for prompt-cache reuse, schema-validated JSON output, fair queuing between apps, and a
dashboard showing where every token went.

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8787/api/v1", api_key="local")
reply = client.chat.completions.create(
    model="anthropic/claude-sonnet-5.5",
    messages=[{"role": "user", "content": "Summarise this changelog in three bullets: ..."}],
)
```

## Highlights

- **OpenRouter wire-compatible.** Chat completions, SSE streaming, `session_id`, `:online` web
  search, `reasoning` effort and OpenRouter's error envelopes. Unsupported parameters follow
  OpenRouter's own ignore-or-reject policy, and the ignored ones are named in a response header
  ([contract](COMPATIBILITY.md)).
- **Structured output you can trust.** `response_format` with `json_schema` works on every model.
  Each provider gets its strongest native constraint, and the gateway then validates every answer
  against the schema itself, allowing one correction turn before a clean 502. The OpenAI SDK's
  `.parse(…, response_format=MyModel)` works unchanged.
- **Quota-aware, multi-account routing.** Several subscriptions per provider. Requests go to the
  account with the lowest observed five-hour/weekly pressure, and every response says why in
  `X-Routing-Reason`. Unknown quota is labelled as unknown, never treated as zero.
- **Priority reserves.** The last 10% of each window is kept for requests marked
  `"priority": true`, so a background job can't starve an urgent one. The policy is editable live,
  and a preview runs the real router before you save.
- **Cache-friendly conversations.** Conversations stay pinned to one account and native session, and
  only the new turn is forwarded, so the provider's prompt cache keeps hitting. Failover happens only
  before the first token, and `Idempotency-Key` retries replay instead of regenerating.
- **Fair admission control.** Global and per-app concurrency caps with per-app queues, so one busy
  agent can't take every slot.
- **Native CLI bridges for agents.** `localrouter-claude` / `localrouter-codex` are drop-in
  replacements for `claude` / `codex` that keep their tools, MCP servers and permissions, but pick
  the subscription centrally. Prompts never pass through the service.
- **A dashboard worth opening.** Token trends, cache efficiency, per-app/model/account breakdowns,
  live quota bars, CSV export, light and dark themes. It is a separate origin with no credentials,
  behind Cloudflare Access or loopback-only. **[Try the demo](https://nikhil1231.github.io/localrouter/)**.
- **Locked down by default.** Tools and MCP are off for the chat API. Inherited API keys are
  stripped so usage can't silently move to pay-per-token billing. It never trusts forwarded headers,
  refuses browser-originated requests, and refuses to bind wildcard addresses without a token.

## How it works

```mermaid
flowchart LR
    subgraph callers["Your scripts, bots and agents"]
        SDK["OpenAI / OpenRouter SDK<br/>curl, any HTTP client"]
        AGENT["Agents that need real tools<br/>(MCP, shell, files)"]
    end

    subgraph lr["LocalRouter"]
        API["OpenRouter-compatible API<br/>validation · SSE · structured output"]
        BRIDGE["CLI bridge<br/>localrouter-claude / -codex"]
        ADMIT["Admission<br/>global + per-app caps, queues"]
        ROUTER["Router<br/>quota pressure · reserves<br/>pinning · failover"]
        DB[("Postgres<br/>conversations · quota<br/>usage buckets · policy")]
        DASH["Dashboard<br/>separate origin"]
    end

    subgraph clis["Official CLIs, unmodified"]
        CC["claude -p"]
        CX["codex exec"]
        AG["agy (experimental)"]
    end

    SDK -->|"/api/v1/chat/completions"| API --> ADMIT --> ROUTER
    AGENT --> BRIDGE -->|"which account?"| ROUTER
    BRIDGE -. "runs the CLI locally,<br/>reports usage only" .-> CC
    ROUTER --> CC & CX & AG
    ROUTER <--> DB
    DB --> DASH
    CC --> S1["Claude subscription(s)"]
    CX --> S2["ChatGPT plan"]
    AG --> S3["Google plan"]
```

A single request, end to end:

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant G as LocalRouter
    participant R as Router
    participant P as CLI process
    C->>G: POST /api/v1/chat/completions (session_id, priority?)
    G->>G: Validate, check history extends the stored conversation
    G->>R: Pick account (pinned? reserve? lowest pressure?)
    R-->>G: claude-work · reason: lowest_observed_usage
    G->>P: Spawn claude -p --resume <session>, new turn on stdin
    P-->>G: Stream deltas + rate_limit_event (quota %)
    G-->>C: SSE chunks, X-Account-ID, X-Routing-Reason
    G->>G: Record quota observation + usage bucket
    Note over G,P: Fails before the first token? Retry on another account<br/>of the same provider. After it? Report, never stitch.
```

## Quick start

You need the CLIs you want to route to, signed in on this machine (`claude auth login`, optionally
`codex login`).

### With Docker (includes Postgres)

```bash
git clone https://github.com/nikhil1231/localrouter && cd localrouter
mkdir -p .localrouter/docker-state
docker compose up -d --build
curl -s http://127.0.0.1:8787/api/v1/models | head
```

Edit [`docker/localrouter.toml`](docker/localrouter.toml) to enable Codex or add a second Claude
account. Your `~/.claude` and `~/.codex` logins are mounted so token refreshes reach both sides.

### With uv

```bash
docker run -d --name localrouter-pg -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=localrouter -e POSTGRES_PASSWORD=localrouter postgres:17-alpine
export DATABASE_URL=postgresql://localrouter:localrouter@127.0.0.1:5432/localrouter

uv sync --locked
uv run localrouter init      # writes localrouter.toml and a private token
uv run localrouter doctor    # checks each login without generating anything
uv run localrouter serve     # http://127.0.0.1:8787/api/v1
```

And the dashboard, on your machine only:

```bash
uv run localrouter dashboard --local    # http://127.0.0.1:8788
```

### Try it

```bash
curl http://127.0.0.1:8787/api/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "anthropic/claude-sonnet-5.5",
  "messages": [{"role": "user", "content": "Give me a haiku about routers."}],
  "response_format": {"type": "json_schema", "json_schema": {"name": "haiku", "schema": {
    "type": "object", "required": ["lines"], "additionalProperties": false,
    "properties": {"lines": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 3}}}}}
}'
```

Every option is documented in [`localrouter.example.toml`](localrouter.example.toml). The
[guide](docs/guide.md) covers streaming, reasoning effort, web search, conversations, priority
reserves, the CLI bridges, telemetry and operations.

## Terms of service and intended use

> [!IMPORTANT]
> **Last checked: 7 December 2026.** This is a summary to help you decide, **not legal advice**.
> Providers change these terms often, so read the linked pages yourself before you rely on any of it.

LocalRouter is built for **one person routing their own subscriptions to their own scripts on their
own machine**. Every provider allows *some* use of its CLI in scripts, and every provider forbids
sharing an account or reselling access. The details differ:

| Provider | Clearly fine | Clearly not allowed | Grey area for a gateway like this |
| --- | --- | --- | --- |
| **Anthropic**: [Claude Code legal & compliance](https://code.claude.com/docs/en/legal-and-compliance), [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) | "An end user … signing in to the unmodified Claude Code binary with their own Claude subscription." LocalRouter only ever runs that binary. | Routing requests through subscription credentials "on behalf of their users". Collecting, storing or intermediating Claude.ai tokens. Making your account "available to anyone else". | The Consumer Terms bar automated access "except … via an Anthropic API Key or where we otherwise explicitly permit it", and `claude -p` isn't explicitly listed. Plan limits "assume ordinary, individual usage". |
| **OpenAI**: [Terms of Use](https://openai.com/policies/row-terms-of-use/), [Codex auth](https://learn.chatgpt.com/docs/auth), [non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) | `codex exec` signed in with ChatGPT is documented for running Codex "in scripts". | Sharing credentials or making the account "available to anyone else". Circumventing "rate limits or restrictions". | The docs *recommend* API keys "for programmatic Codex CLI workflows" and say "Don't expose Codex execution in untrusted or public environments". |
| **Google Antigravity**: [Additional Terms](https://antigravity.google/terms) | Headless CLI use, wrapping it in a third-party UI, calling it as a tool or subagent. | Using its OAuth tokens outside the official runtime. "Sharing, pooling, or reselling" entitlements. **Repurposing the harness "as a raw model proxy for an external agent loop or inference backend".** | The chat API's agy provider sits close to that last clause, so **agy is experimental and off by default**. Violations affect Antigravity access only, with an appeal. |

What that means in practice:

- **Keep it personal.** Run it for your own tools. Don't share the endpoint, put it on the internet
  or offer it to other people. For products or multi-user services, use each provider's **API keys**,
  which is the supported route.
- **Multiple accounts means accounts you hold**, such as a personal and a work subscription. It is
  not a way to stack plans and go past their limits. The reserve and overage guards exist to keep
  usage *under* the limits.
- **The defaults back this up:** it binds loopback only, a token is required for anything wider,
  browser-originated requests are refused, and agy ships disabled.

## Design decisions

The interesting part of this project is its judgment calls rather than the plumbing.
[`docs/design-notes.md`](docs/design-notes.md) records each decision and its trade-off. A few of them:

- **Run the CLI, never borrow its token.** That keeps LocalRouter on the right side of every
  provider's line, at the cost of a process per request.
- **Score accounts by the window that will run out first** (max of five-hour and weekly use), and
  fall back to least-recently-used, *saying so*, when readings are missing.
- **Fail over only before the first token.** A half-streamed answer is reported, never stitched to a
  second one from another account.
- **Refresh a stale "blocked" reading with the router's own one-line probe.** A caller's prompt is
  never used to test an account.
- **Validate structured output in the gateway**, because "the model was told to return JSON" is not
  a guarantee.
- **Keep the dashboard on its own origin** with no credentials, no database access and a strict CSP.

## Dashboard

<p align="center">
  <img src="docs/images/dashboard-dark.png" width="49%" alt="Dashboard in dark mode" />
  <img src="docs/images/routing.png" width="49%" alt="Routing and priority settings with a live preview" />
</p>

The [public demo](https://nikhil1231.github.io/localrouter/) runs the real dashboard code
unmodified on GitHub Pages:

- Its data is synthetic but recorded **from the real backend**. `scripts/demo_fixtures.py` seeds a
  throwaway database and saves what the API returns, so the demo always matches the real format.
- The Routing page previews policies with a JavaScript port of the router.
  [A test](tests/test_demo_router.mjs) checks the port against the Python router on every recorded
  case.

## Project layout

```
src/localrouter/
  app.py            OpenRouter-compatible HTTP API, admin and telemetry endpoints
  service.py        Admission control, conversations, failover, quota probes
  routing.py        Account selection: pressure scores, reserves, affinity
  claude.py codex.py agy.py   One adapter per CLI: argv, isolation, event parsing
  structured.py     response_format → native constraint or prompt, then jsonschema validation
  cli_bridge.py     Stdlib-only host bridges (localrouter-claude / -codex / -exec)
  dashboard.py      Separate-origin dashboard server (Cloudflare Access or --local)
  web/              Dashboard frontend: vanilla JS modules + Chart.js, no build step
demo/               Static demo: fetch shim, router port, recorded fixtures
docs/               Guide, design notes, screenshots
```

## Development

```bash
export TEST_DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/postgres   # may CREATE DATABASE
uv run pytest -q                 # ~200 tests, each on a throwaway database
node --test tests/*.mjs          # dashboard data logic + router-port parity
uv run ruff check . && uv run ruff format --check .
python3 scripts/build_demo.py site && python3 -m http.server -d site   # the demo, locally
```

Tests use fake adapters and small local subprocesses, so they need no subscription. CI runs all of
the above, plus a Docker build, on every push.

## Security

See [SECURITY.md](SECURITY.md) for the threat model and how to report a vulnerability.

## License

[MIT](LICENSE) © 2026 Nikhil Kunde. Chart.js is bundled under its
[MIT license](src/localrouter/web/vendor/Chart.js-LICENSE.md). LocalRouter is an independent project,
not affiliated with or endorsed by Anthropic, OpenAI, Google or OpenRouter.
