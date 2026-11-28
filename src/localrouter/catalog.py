"""Discover subscription models through the CLIs, without making inference calls."""

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager

from .agy import account_env as agy_env
from .claude import account_env as claude_env
from .codex import account_env as codex_env
from .config import Model
from .errors import GatewayError
from .process import capture, start_error, stop_process

logger = logging.getLogger(__name__)
MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._\[\]-]*\Z")
DISCOVERY_TIMEOUT = 20


def model(provider, name):
    if not isinstance(name, str) or not MODEL_ID.fullmatch(name):
        raise ValueError("Invalid model identifier")
    return Model(id=f"{provider}/{name}", provider=provider, cli_model=name)


def claude_models(rows):
    found = {}
    for row in rows:
        value = row["value"]
        resolved = row.get("resolvedModel") or value
        model("claude", value)
        model("claude", resolved)
        if not resolved.startswith("claude-"):
            # Older CLIs can return aliases without a resolved model name.
            entry = model("claude", value)
            found[entry.id] = entry
            continue
        entry = model("claude", resolved)
        slug = re.sub(r"-(\d+)-(\d+)(?=-|$)", r"-\1.\2", resolved, count=1)
        entry.id = f"anthropic/{slug}"
        found[entry.id] = entry
        if not value.startswith("claude-"):
            alias = model("claude", value)
            # 'default' is a picker value; pass the resolved model to the CLI.
            if value == "default":
                alias.cli_model = resolved
            found[alias.id] = alias
    return list(found.values())


@asynccontextmanager
async def protocol_process(argv, env, cwd):
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env=env,
            cwd=cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            limit=2_000_000,
        )
    except OSError as exc:
        raise start_error(exc) from exc
    try:
        yield proc
    finally:
        proc.stdin.close()
        await stop_process(proc)


async def exchange(proc, message, matches):
    proc.stdin.write((json.dumps(message) + "\n").encode())
    await proc.stdin.drain()
    while line := await proc.stdout.readline():
        event = json.loads(line)
        if not isinstance(event, dict):
            raise ValueError("Expected a protocol object")
        if matches(event):
            return event
    raise ValueError("CLI exited before replying to model discovery")


async def discover(settings, account):
    workdir = settings.state_dir / "work" / account.id
    workdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    async with asyncio.timeout(DISCOVERY_TIMEOUT):
        if account.provider == "agy":
            code, output = await capture(
                [settings.agy_binary, "models"],
                env=agy_env(account),
                cwd=workdir,
                timeout=DISCOVERY_TIMEOUT,
                limit=1_000_000,
            )
            if code:
                raise ValueError("agy model discovery failed")
            return [
                model("agy", line.split("\t", 1)[0]) for line in output.splitlines() if "\t" in line
            ]
        if account.provider == "claude":
            args = [
                settings.claude_binary,
                "--safe-mode",
                "--restricted",
                "-p",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--verbose",
                "--tools",
                "",
                "--strict-mcp-config",
                "--mcp-config",
                '{"mcpServers":{}}',
                "--setting-sources",
                "",
            ]
            env = claude_env(account)
            # The inference adapter disables background traffic, including the remote
            # feature flags that determine the full model picker. Discovery needs them.
            env.pop("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", None)
            async with protocol_process(args, env, workdir) as proc:
                event = await exchange(
                    proc,
                    {
                        "type": "control_request",
                        "request_id": "models",
                        "request": {"subtype": "initialize"},
                    },
                    lambda e: (
                        e.get("type") == "control_response"
                        and e.get("response", {}).get("request_id") == "models"
                    ),
                )
                return claude_models(event["response"]["response"]["models"])
        args = [settings.codex_binary, "app-server", "--listen", "stdio://"]
        async with protocol_process(args, codex_env(account), workdir) as proc:
            await exchange(
                proc,
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {"clientInfo": {"name": "localrouter", "version": "0.1.0"}},
                },
                lambda e: e.get("id") == 1,
            )
            proc.stdin.write(b'{"method":"initialized"}\n')
            found, cursor, cursors = [], None, set()
            while True:
                event = await exchange(
                    proc,
                    {
                        "id": 2,
                        "method": "model/list",
                        "params": {"includeHidden": True, "limit": 100, "cursor": cursor},
                    },
                    lambda e: e.get("id") == 2,
                )
                result = event["result"]
                found.extend(model("codex", row["model"]) for row in result["data"])
                cursor = result.get("nextCursor")
                if not cursor:
                    return found
                if cursor in cursors:
                    raise ValueError("Repeated model-list cursor")
                cursors.add(cursor)


class ModelCatalog:
    def __init__(self, settings):
        self.settings = settings
        self.configured = list(settings.models)
        self.discovered = {}

    async def refresh(self):
        # Serial discovery keeps CLI memory use bounded on small hosts.
        for account in self.settings.accounts:
            if not account.enabled:
                continue
            try:
                models = await discover(self.settings, account)
                if not models:
                    raise ValueError("Empty model catalog")
            except (
                GatewayError,
                OSError,
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                TimeoutError,
            ) as exc:
                # Never log raw CLI output, which can contain credentials or profile details.
                logger.warning(
                    "Model discovery failed for %s (%s); keeping previous models",
                    account.id,
                    type(exc).__name__,
                )
                continue
            self.discovered[account.id] = models
        found = {}
        for account in self.settings.accounts:
            if not account.enabled:
                continue
            for entry in self.discovered.get(account.id, []):
                if entry.id in found:
                    found[entry.id].accounts.append(account.id)
                else:
                    found[entry.id] = entry.model_copy(update={"accounts": [account.id]})
        # Explicit mappings and metadata win; their order also preserves default selection.
        configured = {entry.id: entry for entry in self.configured}
        self.settings.models = list(configured.values()) + [
            entry for key, entry in found.items() if key not in configured
        ]
        logger.info("Model catalog contains %d models", len(self.settings.models))

    async def run(self):
        while True:
            await asyncio.sleep(self.settings.model_refresh_interval)
            await self.refresh()
