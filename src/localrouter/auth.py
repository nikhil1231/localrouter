import asyncio
import json
from contextlib import suppress

from .claude import account_env
from .errors import GatewayError
from .process import stop_process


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
        async with asyncio.timeout(10):
            chunks = []
            size = 0
            while chunk := await proc.stdout.read(4096):
                size += len(chunk)
                if size > 64_000:
                    raise GatewayError(
                        "authentication_failed", "Authentication output exceeded limit", 503
                    )
                chunks.append(chunk)
            output = b"".join(chunks)
            await proc.wait()
        value = json.loads(output)
        if (
            not value.get("loggedIn")
            or value.get("authMethod") != "claude.ai"
            or value.get("apiProvider") != "firstParty"
            or not value.get("subscriptionType")
        ):
            raise GatewayError(
                "authentication_failed", "Account needs a Claude subscription login", 503
            )
        if value.get("configDirectory") and value["configDirectory"] != str(account.config_dir):
            raise GatewayError(
                "authentication_failed", "CLI used an unexpected account directory", 503
            )
        return value
    except (TimeoutError, ValueError) as exc:
        raise GatewayError(
            "authentication_failed", "Could not verify subscription authentication", 503
        ) from exc
    finally:
        with suppress(ProcessLookupError):
            await stop_process(proc)
