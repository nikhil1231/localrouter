<div align="center">

<img src="src/localrouter/web/icon.svg" width="72" height="72" alt="" />

# LocalRouter

An OpenRouter-compatible API that runs requests through the Claude Code, Codex and Antigravity
CLIs, using subscriptions you're already signed in to.

[![CI](https://github.com/nikhil1231/localrouter/actions/workflows/ci.yml/badge.svg)](https://github.com/nikhil1231/localrouter/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776ab)

[Dashboard demo](https://nikhil1231.github.io/localrouter/) ·
[Design notes](docs/design-notes.md) · [Guide](docs/guide.md) · [Compatibility](COMPATIBILITY.md)

<img src="docs/images/dashboard-light.png" alt="The LocalRouter usage dashboard: token totals, cache hit rate, daily activity and per-subscription quota" width="900" />

</div>

---

I have a few small scripts and agents on a home server that need an LLM, and I already pay for
Claude and ChatGPT subscriptions. LocalRouter lets those scripts use the subscriptions through an
ordinary OpenAI-style endpoint instead of a separate pay-per-token API key.

Each request runs the official CLI (`claude -p`, `codex exec`) as a subprocess, under a profile
you logged in to yourself. LocalRouter never reads or copies the login tokens. On top of that it
picks which account to use based on remaining quota, keeps conversations on one account so the
prompt cache keeps working, validates JSON output against a schema, and records token usage for a
dashboard.

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8787/api/v1", api_key="local")
reply = client.chat.completions.create(
    model="anthropic/claude-sonnet-5.5",
    messages=[{"role": "user", "content": "Summarise this changelog in three bullets: ..."}],
)
```

## Features

- **OpenRouter request and response format**: chat completions, SSE streaming, `session_id`,
  `:online` web search, `reasoning` effort and the same error shapes. Parameters the CLIs can't
  support are ignored the way OpenRouter ignores them, and listed in a response header. See
  [COMPATIBILITY.md](COMPATIBILITY.md).
- **Structured output** with `response_format` on every model. The gateway checks each answer
  against the schema, allows one correction turn, and otherwise returns a 502.
- **Several accounts per provider.** New conversations go to the account with the most quota left
  over its five-hour and weekly windows. The `X-Routing-Reason` header says why that account was
  chosen.
- **Priority reserve.** By default the last 10% of each window is held back for requests marked
  `"priority": true`. Editable from the dashboard.
- **Conversations stay on one account and one CLI session**, so only the new turn is sent. If an
  account fails before any output, the request moves to another account. After output has started,
  the error is returned instead.
- **Concurrency limits** overall and per calling app, with a queue for each app.
- **CLI wrappers** (`localrouter-claude`, `localrouter-codex`) for agents that need the CLIs' own
  tools and MCP servers. They ask LocalRouter which account to use, then run the CLI locally.
  Prompts don't go through the service.
- **Dashboard** with token usage by app, model and account, cache hit rate and current quota.
  It runs as a separate process with no credentials, behind Cloudflare Access or on localhost only.
- **Restrictive defaults.** The chat API runs the CLIs with tools and MCP turned off, strips any
  inherited API keys, only listens on loopback unless a token is set, and rejects requests sent
  from a browser.

## How it works

```mermaid
%%{init: {"themeVariables": {"fontSize": "20px"}, "flowchart": {"nodeSpacing": 40, "rankSpacing": 55, "wrappingWidth": 400}}}%%
flowchart TB
    SDK["Your scripts<br/>(OpenAI / OpenRouter SDK)"]
    AGENT["Your agents<br/>(need tools, MCP, shell)"]
    API["LocalRouter chat API"]
    BRIDGE["localrouter-claude / -codex"]
    ROUTER["Router<br/>picks the account"]
    DB[("Postgres<br/>quota, usage")]
    DASH["Dashboard"]
    CLIS["claude -p · codex exec · agy<br/>tools off"]
    NATIVE["claude / codex<br/>with tools"]
    SUBS[("Your subscriptions")]

    SDK --> API --> ROUTER
    AGENT --> BRIDGE
    BRIDGE -. "which account?" .-> ROUTER
    ROUTER --> CLIS --> SUBS
    BRIDGE --> NATIVE --> SUBS
    ROUTER <--> DB --> DASH
```

One chat API request, including the failover rule:

```mermaid
%%{init: {"themeVariables": {"fontSize": "21px"}, "sequence": {"messageFontSize": "21px", "actorFontSize": "20px", "noteFontSize": "18px", "messageMargin": 42, "boxMargin": 12, "actorMargin": 30, "width": 130, "height": 56, "wrap": false}}}%%
sequenceDiagram
    autonumber
    participant C as Client
    participant A as Chat API
    participant R as Router
    participant P as claude -p
    C->>A: POST /chat/completions<br/>session_id, priority?
    A->>A: Admission queue for this app
    A->>A: Check history extends<br/>the stored conversation
    A->>R: Which account?
    R->>R: Pinned to an account?<br/>Else skip accounts in reserve,<br/>pick lowest quota use
    R-->>A: claude-work,<br/>lowest_observed_usage
    A->>P: claude -p --resume <session><br/>(new turn on stdin)
    loop while generating
        P-->>A: text delta
        A-->>C: SSE chunk
    end
    P-->>A: rate_limit_event (quota %)
    A-->>C: done + X-Account-ID,<br/>X-Routing-Reason
    A->>A: Save quota reading,<br/>usage bucket
    alt fails before the first token
        A->>P: Retry on another account,<br/>replaying the history
    else fails after text was sent
        A-->>C: Error, never stitched
    end
```

## Quick start

You need the CLIs you want to use, logged in on this machine (`claude auth login`, and
`codex login` if you want Codex).

### Docker (includes Postgres)

```bash
git clone https://github.com/nikhil1231/localrouter && cd localrouter
mkdir -p .localrouter/docker-state
docker compose up -d --build
curl -s http://127.0.0.1:8787/api/v1/models | head
```

Edit [`docker/localrouter.toml`](docker/localrouter.toml) to enable Codex or add another Claude
account. `~/.claude` and `~/.codex` are mounted so token refreshes work both inside and outside
the container.

### uv

```bash
docker run -d --name localrouter-pg -p 127.0.0.1:5432:5432 \
  -e POSTGRES_USER=localrouter -e POSTGRES_PASSWORD=localrouter postgres:17-alpine
export DATABASE_URL=postgresql://localrouter:localrouter@127.0.0.1:5432/localrouter

uv sync --locked
uv run localrouter init      # writes localrouter.toml and a token
uv run localrouter doctor    # checks each login without running a prompt
uv run localrouter serve     # http://127.0.0.1:8787/api/v1
```

Dashboard, localhost only:

```bash
uv run localrouter dashboard --local    # http://127.0.0.1:8788
```

### Example request

```bash
curl http://127.0.0.1:8787/api/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "anthropic/claude-sonnet-5.5",
  "messages": [{"role": "user", "content": "Give me a haiku about routers."}],
  "response_format": {"type": "json_schema", "json_schema": {"name": "haiku", "schema": {
    "type": "object", "required": ["lines"], "additionalProperties": false,
    "properties": {"lines": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 3}}}}}
}'
```

All settings are in [`localrouter.example.toml`](localrouter.example.toml). The
[guide](docs/guide.md) covers streaming, reasoning, web search, conversations, the priority
reserve, the CLI wrappers, telemetry and running it.

## Terms of service

> [!IMPORTANT]
> **Last checked 7 December 2026.** My reading of the terms, not legal advice. They change often,
> so check the linked pages yourself.

This is meant for one person using their own subscriptions from their own scripts. All three
providers allow some scripted use of their CLI, and all three forbid sharing accounts or reselling
access.

| Provider | Allowed | Not allowed | Unclear |
| --- | --- | --- | --- |
| **Anthropic** ([Claude Code legal](https://code.claude.com/docs/en/legal-and-compliance), [Consumer Terms](https://www.anthropic.com/legal/consumer-terms)) | "An end user … signing in to the unmodified Claude Code binary with their own Claude subscription." | Routing requests through subscription credentials "on behalf of their users"; collecting or passing on Claude.ai tokens; making an account "available to anyone else". | The Consumer Terms bar automated access "except … via an Anthropic API Key or where we otherwise explicitly permit it", and `claude -p` isn't explicitly mentioned. |
| **OpenAI** ([Terms of Use](https://openai.com/policies/row-terms-of-use/), [Codex auth](https://learn.chatgpt.com/docs/auth), [non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)) | `codex exec` with a ChatGPT login is documented for use "in scripts". | Sharing credentials; getting round "rate limits or restrictions". | The docs recommend API keys "for programmatic Codex CLI workflows". |
| **Google Antigravity** ([Additional Terms](https://antigravity.google/terms)) | Headless CLI use, wrapping it in another UI, calling it as a tool. | Using its OAuth tokens outside the official runtime; "sharing, pooling, or reselling"; using the harness "as a raw model proxy for an external agent loop or inference backend". | The agy provider in the chat API is close to that last point, so it is off by default and marked experimental. |

In practice:

- Use it for your own tools. Don't share the endpoint or expose it to the internet. For anything
  with other users, use the providers' API keys.
- "Several accounts" means accounts you actually hold, e.g. a personal and a work subscription. It
  isn't for stacking plans to get past their limits.
- The defaults follow this: loopback only, a token for anything wider, and agy disabled.

## Design notes

[`docs/design-notes.md`](docs/design-notes.md) explains the main decisions and their costs. In
short:

- It runs the CLI rather than reusing its token. That costs a process per request.
- Accounts are compared on whichever quota window is closer to running out. If there's no recent
  reading, it falls back to least-recently-used and says so in the header.
- Failover only happens before the first token, so two partial answers are never joined.
- If an account looks blocked on an old reading, the router sends its own short test prompt to
  check. It never uses a caller's prompt for that.
- Structured output is validated by the gateway, not left to the model.
- The dashboard has no credentials or database access and a strict CSP.

## Dashboard

<p align="center">
  <img src="docs/images/dashboard-dark.png" width="49%" alt="Dashboard in dark mode" />
  <img src="docs/images/routing.png" width="49%" alt="Routing and priority settings with a live preview" />
</p>

The [demo](https://nikhil1231.github.io/localrouter/) is the real dashboard code on GitHub Pages
with made-up data. The data was recorded from the real API against a test database
(`scripts/demo_fixtures.py`). The routing page uses a JavaScript copy of the router, and
[a test](tests/test_demo_router.mjs) checks it gives the same results as the Python one.

## Layout

```
src/localrouter/
  app.py            HTTP API, admin and telemetry endpoints
  service.py        Admission, conversations, failover, quota checks
  routing.py        Account selection
  claude.py codex.py agy.py   One adapter per CLI
  structured.py     response_format handling and schema validation
  cli_bridge.py     localrouter-claude / -codex / -exec (stdlib only)
  dashboard.py      Dashboard server
  web/              Dashboard frontend (plain JS + Chart.js, no build step)
demo/               Static demo: fetch shim, router copy, recorded data
docs/               Guide, design notes, screenshots
```

## Development

```bash
export TEST_DATABASE_URL=postgresql://user:pass@127.0.0.1:5432/postgres   # may CREATE DATABASE
uv run pytest -q
node --test tests/*.mjs
uv run ruff check . && uv run ruff format --check .
python3 scripts/build_demo.py site && python3 -m http.server -d site   # demo, locally
```

The tests use fake adapters, so they don't need a subscription. CI runs them and a Docker build on
every push.

## Security

See [SECURITY.md](SECURITY.md).

## Licence

[MIT](LICENSE) © 2026 Nikhil Kunde. Chart.js is included under its
[MIT licence](src/localrouter/web/vendor/Chart.js-LICENSE.md). Not affiliated with Anthropic,
OpenAI, Google or OpenRouter.
