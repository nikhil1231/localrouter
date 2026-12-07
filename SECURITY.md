# Security

## Reporting a vulnerability

Please use GitHub's **private vulnerability reporting** (Security tab → "Report a vulnerability")
rather than a public issue. You'll get an acknowledgement within a few days.

## Threat model

LocalRouter turns personal subscriptions into an API, so **anyone who can reach that API can spend
those subscriptions and read conversation state**. The design assumes:

| Boundary | How it is enforced |
| --- | --- |
| Who may call the API | `auth_mode = "token"` (bearer token), or `local` mode: loopback and explicitly listed private container networks only. Real TCP peer addresses are checked, and forwarded headers are ignored. |
| Web pages in your browser | Any request with browser `Origin` / `Sec-Fetch-*` headers is refused, which blocks CSRF and DNS rebinding against a local service. |
| Network exposure | `local` mode refuses to bind wildcard or non-private addresses. The Docker setup publishes on loopback only. |
| What a prompt can make the CLI do | Chat API runs have tools and MCP disabled. The exception is server-side web search, and only on request. A run that reports any other tool fails. Codex runs read-only and ephemeral. |
| Billing surprises | Inherited API keys and provider overrides are stripped from child processes. Runs that report paid overage are stopped. |
| The dashboard | Separate process and origin, with no account mounts or database credentials. Cloudflare Access JWTs are verified on every request, or `--local` serves loopback only. Strict CSP, and writes need a custom header and same-origin. |
| Data at rest | Postgres holds conversation history (needed for failover and replay) and token-count aggregates. Telemetry records no prompt or response text. |

### Known limitations

- **agy (Antigravity) cannot have its file-reading tools disabled** in headless mode. An agy prompt
  can read anything the process can see, including other mounted account directories. It is
  experimental and off by default for this reason, among others (see the README's terms section).
- In `local` mode, every allowed local process and container is trusted equally.
- Conversation state is stored in plaintext (under private permissions). Automatic retention is not
  implemented yet.
