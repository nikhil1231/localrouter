# OpenRouter compatibility contract

LocalRouter exposes a compatible text Chat Completions transport, not the entire OpenRouter product. The supported request body can be sent unchanged to either service, using the same configured OpenRouter model ID. Change the base URL to `http://127.0.0.1:8787/api/v1`, or the Docker host-gateway equivalent. Local mode needs no API key and accepts an unused Authorization header if a client keeps one configured.

## Matched behaviour

- `POST /api/v1/chat/completions` and `GET /api/v1/models`; `/v1` is an alias.
- OpenRouter-qualified configured model IDs, including `anthropic/claude-sonnet-5.5` and `anthropic/claude-opus-5.5`. No arbitrary model substitution.
- Text `messages`, including string content, arrays of text parts, `developer` instructions, named messages, and consecutive user messages. No strict alternation requirement.
- `prompt` as an alternative to `messages`; omitted `model` selects the configured default.
- Optional `user`, `metadata`, and `session_id`. User/metadata are accepted as annotations; they do not alter model behaviour.
- Non-streaming completion fields: `id`, `object`, `created`, `model`, `provider`, `choices`, and `usage`. Choices include normalized/native finish reasons, `message`, and nullable `logprobs`.
- SSE chunks use a stable ID and timestamp, `delta` content, final finish reason, an unconditional final usage chunk retaining `choices[0]`, and `[DONE]`.
- Pre-stream errors have numeric HTTP status codes in `error.code`, a message, and diagnostic `error.metadata.error_type`. Mid-stream errors include the completion envelope and a choice with `finish_reason: "error"`.
- `response_format` `json_object` and `json_schema` (with `name`, `schema`, `strict`, `description`). Answers are validated against the schema before they are returned, after one correction turn if needed; a final mismatch is HTTP 502 `invalid_structured_output`. Claude and Codex (strict-subset schemas) constrain output natively; other cases are prompted. See the README.
- Reasoning effort via `reasoning.effort` or `reasoning_effort` on Claude and Codex models (`low`, `medium`, `high`, `xhigh`, `max`; `none`/`minimal` run as `low`).
- Web search via `plugins: [{"id": "web"}]` or the `:online` model suffix on Claude and Codex models. The answer cites sources inline; `annotations` are not produced and plugin options are not applied.
- App-attribution headers such as `HTTP-Referer` and `X-Title` are accepted; they have no local effect.
- Common unsupported generation controls are accepted and ignored by default, following OpenRouter's documented parameter policy. `provider.require_parameters: true` rejects them. `provider.allow_fallbacks: false` prevents account retry.

## Explicit limits

| Feature | Behaviour |
| --- | --- |
| Sampling, output-token controls, stop strings, seed, logprobs, reasoning token budgets, effort on agy | Accepted but not applied; listed in `X-LocalRouter-Ignored-Parameters`; rejected with `require_parameters: true` |
| Text-part `cache_control` | Accepted but ignored; native CLI owns caching; also disclosed in the ignored-parameters header |
| Tools/tool history | Nonempty tools, tool-call history, and required tool choices fail with HTTP 400; empty tools and `none`/`auto` without tools are accepted |
| Images, audio, files, output modalities | Text only; other modalities fail with HTTP 400 |
| JSON/JSON-schema response format | Supported (see above). Streamed answers arrive as one validated chunk. Invalid formats or schemas fail with HTTP 400 and the reason |
| Assistant prefill | Not implemented; final message must be a user turn |
| Provider preferences | `require_parameters` and `allow_fallbacks` only; other routing preferences fail explicitly |
| Web search on agy or in exec mode | HTTP 400 |
| Model fallback arrays, plugins other than `web`, transforms | Not implemented; unsupported fields fail explicitly |
| Responses API and other OpenRouter endpoints | Not implemented; return an error, never a fake completion |
| Codex and agy | Text only (plus web search on Codex). Stateless: each turn replays the transcript. The final text arrives as one SSE chunk; no quota observations |
| Pricing metadata | Local per-request prompt/completion price is zero; this does not describe the subscription fee or upstream paid-overage settings |

`max_tokens` does not truncate output and `stop` does not terminate generation. A caller that depends on those behaviours must use `provider.require_parameters: true`, which returns an explicit unsupported-parameter error. This is wire compatibility, not a promise of identical output or controllability between a CLI and a model API.

Optional session reuse uses `session_id` or `X-Conversation-ID`; normal stateless requests work without either. It is intentionally not inferred from a matching transcript alone, which could merge independent chats. Provider changes are never automatic.

The former custom `localrouter` JSON field has moved to response headers. Internal state may still retain it for saved responses, but it is stripped from the public completion body, including idempotent replays.

## LocalRouter priority extension

Optional `priority` is a strict boolean, default `false`; `true` permits reserved subscription
allowance. This is a LocalRouter extension, not an OpenRouter priority contract. It changes account
eligibility, not model generation or queue ordering. By default normal requests cannot start when
either observed window reaches 90% usage; priority requests can continue below 100%. The reserve
and routing strategy are configurable through the dashboard. Rejections use the normal 503 error
envelope, with `quota_reserved` or `quota_unknown` in `error.metadata.error_type`. Priority is
excluded from the idempotency fingerprint, so a completed request can replay at either priority.

## Verification sources

Checked against official OpenRouter documentation on 12 November 2026:

- [API overview and unsupported-parameter policy](https://openrouter.ai/docs/api_reference/overview)
- [Streaming and the final usage chunk](https://openrouter.ai/docs/api_reference/streaming)
- [Error envelopes and mid-stream errors](https://openrouter.ai/docs/api_reference/errors-and-debugging)
- [Provider routing and require_parameters](https://openrouter.ai/docs/guides/routing/provider-selection)
- [Model catalog](https://openrouter.ai/api/v1/models)

Contract tests cover supported requests, canonical IDs, stream/error envelopes, session continuation, ignored-parameter disclosure, explicit failures, and the local-only trust boundary. A real Claude stream was exercised from a Docker container without an API key.
