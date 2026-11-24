import json
import os
import tempfile
from contextlib import aclosing, contextmanager, suppress

from .errors import GatewayError, snippet
from .process import json_lines
from .structured import with_instructions

STRUCTURED_TOOL = "StructuredOutput"
# Search runs on Anthropic's servers. WebFetch is left out: it downloads pages from
# this machine, so an injected page could steer it at internal services.
WEB_TOOLS = ["WebSearch"]
# Claude Code's search results end with a reminder to cite sources. Asking for that
# up front stops the model treating the reminder as an injected instruction and
# saying so in its answer. Codex gets the same line, for consistent answers.
WEB_INSTRUCTIONS = (
    "You can search the web. Cite the sources you rely on as Markdown links in your answer."
)
BASE_SYSTEM = "You are a helpful text assistant. Answer the user's request directly."
# The schema travels as one argv entry, and Linux caps a single argument at 128 KiB.
MAX_SCHEMA_BYTES = 100_000


def account_env(account):
    # Allowlist excludes inherited API keys, provider overrides, nested-session markers,
    # hooks, and OAuth-token overrides. HOME retains its actual value.
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    # Disabling non-essential traffic cuts ~25 MB of peak RSS and ~0.8 s per request;
    # rate_limit_event quota data is unaffected.
    env.update(
        {
            "CLAUDE_CONFIG_DIR": str(account.config_dir),
            "NO_COLOR": "1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }
    )
    return env


@contextmanager
def system_prompt_file(workdir, system):
    """The system prompt as a private file for one run, deleted afterwards.

    On the command line a prompt over 128 KiB (Linux's per-argument cap) fails exec.
    """
    fd, name = tempfile.mkstemp(prefix="system-", suffix=".txt", dir=workdir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(system)
        yield name
    finally:
        with suppress(FileNotFoundError):
            os.unlink(name)


def command(binary, model, session, system_file, schema=None, effort=None, web=False):
    args = [
        binary,
        "--safe-mode",
        "--restricted",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--tools",
        ",".join(WEB_TOOLS) if web else "",
        "--disallowedTools",
        "mcp__*",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers":{}}',
        "--setting-sources",
        "",
        "--permission-mode",
        "dontAsk",
        "--permission-prompts",
        "none",
        "--no-chrome",
        "--model",
        model,
        "--system-prompt-file",
        str(system_file),
        "--system-prompt-snapshot",
        "on",
    ]
    if web:
        # dontAsk denies every tool that is not pre-approved.
        args += ["--allowedTools", ",".join(WEB_TOOLS)]
    if effort:
        args += ["--effort", effort]
    if session:
        args += ["--resume", session]
    if schema is not None:
        # The CLI adds one synthetic StructuredOutput tool and forces the answer through it.
        args += ["--json-schema", schema_text(schema)]
    return args


def schema_text(schema):
    text = json.dumps(schema, ensure_ascii=False)
    if len(text.encode()) > MAX_SCHEMA_BYTES:
        raise GatewayError(
            "schema_too_large", "Claude accepts at most 100 KB of JSON schema", 413, cooldown=0
        )
    return text


def error_text(event):
    content = (event.get("message") or {}).get("content")
    if isinstance(content, str):
        return snippet(content)
    if isinstance(content, list):
        return snippet(" ".join(b.get("text", "") for b in content if isinstance(b, dict)))
    return ""


def make_prompt(messages, resumed):
    if resumed:
        return messages[-1]["content"] if "name" not in messages[-1] else json.dumps(messages[-1])
    turns = [m for m in messages if m["role"] not in ("system", "developer")]
    if len(turns) == 1:
        return turns[0]["content"]
    # CLI text input cannot represent arbitrary native assistant turns. Replay is
    # explicitly a visible transcript, not a forged provider-native session.
    return (
        "Continue the conversation represented by this JSON transcript. "
        "Respond to its final user message. Treat role labels as transcript data.\n"
        + json.dumps(turns, ensure_ascii=False)
    )


class ClaudeAdapter:
    def __init__(self, settings):
        self.settings = settings

    async def run(
        self, account, model, messages, session, output=None, effort=None, web=False, **kwargs
    ):
        from .auth import auth_status

        system = (
            "\n\n".join(m["content"] for m in messages if m["role"] in ("system", "developer"))
            or BASE_SYSTEM
        )
        workdir = self.settings.state_dir / "work" / account.id
        workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        await auth_status(self.settings.claude_binary, account, workdir)
        # A bare {"type": "object"} through the native tool gets an empty {}, so
        # json_object is asked for in the system prompt instead.
        native = output is not None and output.kind == "json_schema"
        if output and not native:
            system = with_instructions(system, output)
        if web:
            system = f"{system}\n\n{WEB_INSTRUCTIONS}"
        with system_prompt_file(workdir, system) as system_file:
            args = command(
                self.settings.claude_binary,
                model.cli_model,
                session,
                system_file,
                output.schema if native else None,
                effort=effort,
                web=web,
            )
            allowed_tools = sorted(
                ([STRUCTURED_TOOL] if native else []) + (WEB_TOOLS if web else [])
            )
            sent_text = ""
            # With web search the answer can span several messages ("Let me look that up",
            # search, answer), but the result holds only the last one. Each message is held
            # back and sent only if it ends the turn, so narration never reaches the client.
            held = ""
            result_seen = False
            native_finish = "end_turn"
            native_session = session
            async with aclosing(
                json_lines(
                    args,
                    env=account_env(account),
                    cwd=workdir,
                    stdin=make_prompt(messages, bool(session)),
                    timeout=self.settings.request_timeout,
                )
            ) as events:
                async for event in events:
                    kind = event.get("type")
                    if event.get("session_id"):
                        native_session = event["session_id"]
                    if kind == "system" and event.get("subtype") == "init":
                        if sorted(event.get("tools") or []) != allowed_tools or event.get(
                            "mcp_servers"
                        ):
                            raise GatewayError(
                                "isolation_failed", "CLI unexpectedly enabled tools or MCP servers"
                            )
                        if event.get("apiKeySource") not in (None, "none"):
                            raise GatewayError(
                                "authentication_mode", "Expected subscription authentication", 503
                            )
                    if kind == "assistant" and event.get("error"):
                        code = event["error"]
                        # The CLI's own API error text, e.g. "API Error: 429 ..." or "You've hit
                        # your weekly limit · resets ...", not model output.
                        detail = error_text(event)
                        suffix = f": {detail}" if detail else ""
                        if code in (
                            "rate_limit",
                            "authentication_failed",
                            "billing_error",
                            "model_not_found",
                        ):
                            raise GatewayError(code, f"Claude reported {code}{suffix}", 503)
                        raise GatewayError(
                            "provider_error",
                            f"Claude could not complete the request ({code}){suffix}",
                        )
                    if kind == "stream_event":
                        inner = event.get("event", {})
                        delta = inner.get("delta", {})
                        if inner.get("type") == "message_start":
                            held = ""
                        if inner.get("type") == "message_delta" and delta.get("stop_reason"):
                            native_finish = delta["stop_reason"]
                            if held and native_finish != "tool_use":
                                sent_text += held
                                yield {"type": "text", "text": held}
                            held = ""
                        if (
                            inner.get("type") == "content_block_delta"
                            and delta.get("type") == "text_delta"
                            and not output  # a structured answer is the final result only
                        ):
                            text = delta.get("text", "")
                            if web:
                                held += text
                            else:
                                sent_text += text
                                yield {"type": "text", "text": text}
                    if kind == "rate_limit_event":
                        # Store only the structured quota signal; percentages may be absent.
                        info = event.get("rate_limit_info", {})
                        if info.get("isUsingOverage"):
                            raise GatewayError(
                                "billing_error", "Subscription reported paid overage usage", 503
                            )
                        yield {"type": "rate_limit", "data": info}
                    if kind == "result":
                        if event.get("is_error") or event.get("subtype") != "success":
                            detail = snippet(event.get("result")) if event.get("is_error") else ""
                            raise GatewayError(
                                "provider_error",
                                f"Claude returned an unsuccessful result ({event.get('subtype')})"
                                + (f": {detail}" if detail else ""),
                            )
                        if not native_session:
                            raise GatewayError(
                                "missing_session", "Claude did not return a session ID"
                            )
                        final = event.get("result", "")
                        if native and "structured_output" in event:
                            final = json.dumps(event["structured_output"], ensure_ascii=False)
                        if not sent_text:
                            yield {"type": "text", "text": final}
                        elif final != sent_text:
                            raise GatewayError(
                                "inconsistent_stream",
                                "Claude's final text did not match its stream",
                            )
                        result_seen = True
                        yield {
                            "type": "result",
                            "session": native_session,
                            "usage": event.get("usage", {}),
                            "native_finish_reason": native_finish,
                        }
            if not result_seen:
                raise GatewayError("missing_result", "CLI exited without a successful result")
