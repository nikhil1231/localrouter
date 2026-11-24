"""Codex CLI adapter: ChatGPT-subscription turns (text or exec), stateless."""

import json
import os
import uuid
from contextlib import aclosing
from pathlib import Path

from .claude import BASE_SYSTEM, WEB_INSTRUCTIONS, make_prompt
from .errors import GatewayError, snippet
from .process import capture, json_lines
from .structured import openai_strict, with_instructions

EXEC_BASE_SYSTEM = "You are a helpful assistant. Execute the user's request directly."

# Switch off everything that would let the model act in text-only mode.
# The read-only sandbox and an ephemeral session remain as a second layer;
# user config, rules and MCP are ignored.
DISABLED_FEATURES = (
    "shell_tool",
    "apps",
    "plugins",
    "browser_use",
    "computer_use",
    "image_generation",
    "view_image",
    "hooks",
)


def account_env(account):
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    env.update({"CODEX_HOME": str(account.config_dir), "NO_COLOR": "1"})
    return env


async def auth_status(binary, account, cwd):
    code, output = await capture(
        [binary, "login", "status"], env=account_env(account), cwd=cwd, timeout=15
    )
    if code or "chatgpt" not in output.lower():
        raise GatewayError(
            "authentication_failed", "Account needs a Codex login with a ChatGPT subscription", 503
        )
    return {"method": "chatgpt"}


def command(binary, model, schema_file=None, exec_mode=False, effort=None, web=False):
    args = [
        binary,
        "exec",
        "--json",
        "--skip-git-repo-check",
        "--ephemeral",
        "--ignore-user-config",
        "--ignore-rules",
    ]
    if exec_mode:
        args.append("--dangerously-bypass-approvals-and-sandbox")
    else:
        args += ["--sandbox", "read-only"]
        for feature in DISABLED_FEATURES:
            args += ["--disable", feature]
        # Search runs on OpenAI's servers; the shell and every other tool stay off.
        args += ["-c", "web_search=live" if web else "web_search=disabled"]
    if effort:
        args += ["-c", f"model_reasoning_effort={effort}"]
    if schema_file:
        args += ["--output-schema", str(schema_file)]
    return args + ["-m", model, "-"]


def limit_code(text):
    text = text.lower()
    if "reasoning.effort" in text:
        return "effort_unsupported"
    if "invalid_json_schema" in text or "invalid schema for response_format" in text:
        return "schema_unsupported"
    if "usage limit" in text or "rate limit" in text or "quota" in text:
        return "rate_limit"
    if "log in" in text or "login" in text or "unauthorized" in text or "401" in text:
        return "authentication_failed"
    return "provider_error"


class CodexAdapter:
    def __init__(self, settings):
        self.settings = settings

    async def run(
        self,
        account,
        model,
        messages,
        session,
        output=None,
        exec_mode=False,
        cwd=None,
        effort=None,
        web=False,
        **kwargs,
    ):
        flags = {"exec_mode": exec_mode, "effort": effort, "web": web}
        default_system = EXEC_BASE_SYSTEM if exec_mode else BASE_SYSTEM
        system = (
            "\n\n".join(m["content"] for m in messages if m["role"] in ("system", "developer"))
            or default_system
        )
        if web:
            system = f"{system}\n\n{WEB_INSTRUCTIONS}"
        workdir = self.settings.state_dir / "work" / account.id
        workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        await auth_status(self.settings.codex_binary, account, workdir)
        if exec_mode and cwd is not None:
            run_dir = Path(cwd).expanduser().resolve()
            if not run_dir.is_dir():
                raise GatewayError("invalid_cwd", f"Working directory does not exist: {cwd}", 400)
        else:
            run_dir = workdir
        native = output is not None and openai_strict(output.schema)
        if native:
            try:
                answer, usage = await self._turn(
                    account, model, messages, system, workdir, run_dir, output, flags
                )
            except GatewayError as exc:
                # OpenAI rejects some keywords even inside the strict subset; prompt instead.
                if exc.code != "schema_unsupported":
                    raise
                native = False
        if not native:
            system = with_instructions(system, output)
            answer, usage = await self._turn(
                account, model, messages, system, workdir, run_dir, None, flags
            )
        yield {"type": "text", "text": answer}
        yield {"type": "result", "session": "", "usage": usage, "native_finish_reason": "end_turn"}

    async def _turn(self, account, model, messages, system, workdir, run_dir, output, flags):
        # Codex has no system-prompt flag, and sessions are ephemeral: every turn
        # replays the visible transcript (see make_prompt).
        prompt = f"[System instructions]\n{system}\n[End system instructions]\n\n" + make_prompt(
            messages, False
        )
        schema_file = None
        if output:
            schema_file = workdir / f"schema-{uuid.uuid4().hex}.json"
            schema_file.write_text(json.dumps(output.schema))
        try:
            return await self._exec(account, model, prompt, run_dir, schema_file, **flags)
        finally:
            if schema_file:
                schema_file.unlink(missing_ok=True)

    async def _exec(
        self, account, model, prompt, run_dir, schema_file, exec_mode=False, effort=None, web=False
    ):
        answer = None
        usage = {}
        failure = None
        done = False
        async with aclosing(
            json_lines(
                command(
                    self.settings.codex_binary,
                    model.cli_model,
                    schema_file,
                    exec_mode=exec_mode,
                    effort=effort,
                    web=web,
                ),
                env=account_env(account),
                cwd=run_dir,
                stdin=prompt,
                timeout=self.settings.request_timeout,
            )
        ) as events:
            async for event in events:
                kind = event.get("type")
                item = event.get("item") or {}
                if kind == "item.completed" and item.get("type") == "agent_message":
                    # Earlier messages are narration; the last one is the answer.
                    answer = item.get("text", "")
                elif kind == "turn.completed":
                    raw = event.get("usage", {})
                    cached = raw.get("cached_input_tokens", 0)
                    usage = {
                        "input_tokens": max(0, raw.get("input_tokens", 0) - cached),
                        "cache_read_input_tokens": cached,
                        "output_tokens": raw.get("output_tokens", 0),
                    }
                    done = True
                elif kind == "turn.failed" or (kind == "error" and not done):
                    error = event.get("error")
                    detail = (
                        event.get("message")
                        or (error.get("message") if isinstance(error, dict) else None)
                        or json.dumps(error or "")
                    )
                    failure = limit_code(str(detail))
                if kind == "turn.failed":
                    break
        if failure == "schema_unsupported":
            raise GatewayError(failure, "OpenAI rejected the output schema", 400)
        if failure == "effort_unsupported":
            raise GatewayError(failure, f"Model {model.cli_model} does not take this effort", 400)
        if failure and not done:
            raise GatewayError(failure, f"Codex reported {failure}: {snippet(detail)}", 503)
        if not done:
            raise GatewayError("missing_result", "CLI exited without a completed turn")
        if not answer:
            if exec_mode and done:
                answer = "Completed."
            else:
                raise GatewayError("provider_error", "Codex produced no text")
        return answer, usage
