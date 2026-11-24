import asyncio
import json
from contextlib import suppress

from .claude import account_env
from .errors import AUTH_CHECK_COOLDOWN, GatewayError, snippet
from .process import stop_process

AUTH_TIMEOUT = 20


async def auth_status(binary, account, cwd):
    try:
        proc = await asyncio.create_subprocess_exec(
            binary,
            "--safe-mode",
            "--setting-sources",
            "",
            "auth",
            "status",
            cwd=cwd,
            env=account_env(account),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise GatewayError("cli_unavailable", "Claude executable is unavailable", 503) from exc
    try:
        async with asyncio.timeout(AUTH_TIMEOUT):
            chunks = []
            size = 0
            while chunk := await proc.stdout.read(4096):
                size += len(chunk)
                if size > 64_000:
                    raise GatewayError(
                        "authentication_failed",
                        "Claude auth status check printed more than 64 KB",
                        503,
                        cooldown=AUTH_CHECK_COOLDOWN,
                    )
                chunks.append(chunk)
            output = b"".join(chunks)
            code = await proc.wait()
    except TimeoutError as exc:
        raise GatewayError(
            "authentication_failed",
            f"Claude auth status check timed out after {AUTH_TIMEOUT}s",
            503,
            cooldown=AUTH_CHECK_COOLDOWN,
        ) from exc
    else:
        try:
            value = json.loads(output)
            if not isinstance(value, dict):
                raise ValueError("not an object")
        except ValueError as exc:
            raise GatewayError(
                "authentication_failed",
                f"Claude auth status check exited {code} without a JSON status: "
                + snippet(output.decode(errors="replace"), 200),
                503,
                cooldown=AUTH_CHECK_COOLDOWN,
            ) from exc
        state = ", ".join(
            f"{k}={value.get(k)}"
            for k in ("loggedIn", "authMethod", "apiProvider", "subscriptionType")
        )
        if (
            not value.get("loggedIn")
            or value.get("authMethod") != "claude.ai"
            or value.get("apiProvider") != "firstParty"
            or not value.get("subscriptionType")
        ):
            raise GatewayError(
                "authentication_failed",
                f"Account needs a Claude subscription login ({state})",
                503,
            )
        if value.get("configDirectory") and value["configDirectory"] != str(account.config_dir):
            raise GatewayError(
                "authentication_failed", "CLI used an unexpected account directory", 503
            )
        return value
    finally:
        with suppress(ProcessLookupError):
            await stop_process(proc)
