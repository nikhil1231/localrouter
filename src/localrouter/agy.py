"""Antigravity (agy) CLI adapter: stateless text turns in a dedicated HOME."""

import json
import os
from contextlib import aclosing

from .claude import BASE_SYSTEM, make_prompt
from .errors import GatewayError, snippet
from .process import json_lines
from .structured import with_instructions

MAX_PROMPT_BYTES = 100_000  # the prompt travels as one argv entry (Linux caps one at 128 KiB)


def state_dir(account):
    # The account's config_dir is the HOME the CLI sees, so its conversations and
    # token live apart from any interactive agy use.
    return account.config_dir / ".gemini" / "antigravity-cli"


def account_env(account):
    keep = ("PATH", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE", "SSL_CERT_DIR")
    env = {key: os.environ[key] for key in keep if key in os.environ}
    env.update({"HOME": str(account.config_dir), "NO_COLOR": "1"})
    return env


def auth_status(account):
    token = state_dir(account) / "antigravity-oauth-token"
    try:
        value = json.loads(token.read_text())
        method = value["auth_method"]
        if not value["token"]:
            raise KeyError("token")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise GatewayError(
            "authentication_failed", "Account needs an agy login (no usable token)", 503
        ) from exc
    return {"method": method}


def failure_code(response):
    text = json.dumps(response).lower()
    if "quota" in text or "rate limit" in text or "resource_exhausted" in text or "429" in text:
        return "rate_limit"
    if "unauthenticated" in text or "login" in text or "401" in text:
        return "authentication_failed"
    return "provider_error"


class AgyAdapter:
    def __init__(self, settings):
        self.settings = settings

    async def run(self, account, model, messages, session, output=None, **kwargs):
        system = (
            "\n\n".join(m["content"] for m in messages if m["role"] in ("system", "developer"))
            or BASE_SYSTEM
        )
        # agy's own --json-schema is unreliable (Gemini goes looking for tools and returns
        # nothing), so the schema is asked for in the prompt and validated by the gateway.
        system = with_instructions(system, output)
        auth_status(account)
        workdir = self.settings.state_dir / "work" / account.id
        workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
        prompt = f"[System instructions]\n{system}\n[End system instructions]\n\n" + make_prompt(
            messages, False
        )
        if len(prompt.encode()) > MAX_PROMPT_BYTES:
            raise GatewayError(
                "prompt_too_large", "agy accepts at most 100 KB of prompt text per turn", 413
            )
        args = [
            self.settings.agy_binary,
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--model",
            model.cli_model,
            f"--prompt={prompt}",
        ]
        result = None
        async with aclosing(
            json_lines(
                args,
                env=account_env(account),
                cwd=workdir,
                stdin="",
                timeout=self.settings.request_timeout,
            )
        ) as events:
            async for event in events:
                if event.get("event") == "result":
                    result = event.get("result") or {}
        if result is None:
            raise GatewayError("missing_result", "CLI exited without a result")
        if result.get("status") != "SUCCESS":
            code = failure_code(result)
            detail = snippet(result.get("error") or result.get("status"))
            raise GatewayError(code, f"agy reported {code}: {detail}", 503)
        answer = (result.get("response") or "").strip()
        if not answer:
            # Headless mode auto-denies any tool that needs permission and then ends the turn.
            raise GatewayError("provider_error", "agy produced no text")
        raw = result.get("usage", {})
        usage = {
            "input_tokens": raw.get("input_tokens", 0),
            "cache_read_input_tokens": raw.get("cache_read_tokens", 0),
            "output_tokens": raw.get("output_tokens", 0) + raw.get("thinking_tokens", 0),
        }
        yield {"type": "text", "text": answer}
        yield {"type": "result", "session": "", "usage": usage, "native_finish_reason": "end_turn"}
