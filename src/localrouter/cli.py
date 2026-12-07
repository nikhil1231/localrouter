import argparse
import asyncio
import json
import logging
import os
import secrets
from pathlib import Path

import uvicorn

from . import agy, codex
from .app import create_app
from .auth import auth_status
from .config import load_settings
from .errors import GatewayError
from .listeners import listeners

TEMPLATE = """# LocalRouter configuration. See localrouter.example.toml for every option.
# Account directories are independent; no credentials are copied by init.
state_dir = ".localrouter"
auth_mode = "local"
default_model = "anthropic/claude-sonnet-5.5"
concurrency = 1      # running requests, all apps together
# app_concurrency = 1  # running requests per calling app (defaults to concurrency)
max_queue = 8        # waiting requests per app
queue_timeout = 30
request_timeout = 180

[[accounts]]
id = "claude-a"
provider = "claude"
config_dir = "~/.claude"
enabled = true

[[accounts]]
id = "claude-b"
provider = "claude"
config_dir = ".localrouter/accounts/claude-b"
enabled = false

[[accounts]]
id = "codex"
provider = "codex"
config_dir = "~/.codex"
enabled = false

# Experimental, off by default: Antigravity's terms bar using its harness as a "raw model proxy"
# for an external inference backend. Read the README's terms section before enabling it.
[[accounts]]
id = "agy"
provider = "agy"
config_dir = ".localrouter/accounts/agy" # the HOME agy sees; needs .gemini/antigravity-cli/antigravity-oauth-token
enabled = false

[[models]]
id = "anthropic/claude-sonnet-5.5"
provider = "claude"
cli_model = "claude-sonnet-5-5"

[[models]]
id = "anthropic/claude-opus-5.5"
provider = "claude"
cli_model = "claude-opus-5-5"
"""


def initialize(path):
    if path.exists():
        raise ValueError(f"Configuration already exists: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x") as file:
        file.write(TEMPLATE)
    state = path.parent / ".localrouter"
    state.mkdir(mode=0o700, exist_ok=True)
    token_path = state / "token"
    if not token_path.exists():
        descriptor = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w") as file:
            file.write(secrets.token_urlsafe(32) + "\n")
    print(f"Created {path.resolve()}; access token stored in {token_path.resolve()}")


async def doctor(settings):
    seen = set()
    failures = False
    settings.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for account in settings.accounts:
        if not account.enabled:
            print(f"{account.id}: disabled")
            continue
        try:
            if account.provider == "codex":
                value = await codex.auth_status(settings.codex_binary, account, settings.state_dir)
                print(f"{account.id}: Codex authenticated ({value['method']}); quota unknown")
                continue
            if account.provider == "agy":
                value = agy.auth_status(account)
                print(f"{account.id}: agy token present ({value['method']}); quota unknown")
                continue
            value = await auth_status(settings.claude_binary, account, settings.state_dir)
            identity = (value.get("email"), value.get("orgId"))
            if identity in seen:
                print(
                    f"{account.id}: duplicate account identity; do not count as a second allowance"
                )
                failures = True
            else:
                print(
                    f"{account.id}: subscription authenticated ({value.get('subscriptionType')}); quota unknown"
                )
            seen.add(identity)
        except GatewayError as exc:
            print(f"{account.id}: {exc.message}")
            failures = True
    return 1 if failures else 0


def main():
    parser = argparse.ArgumentParser(description="Local subscription-backed chat gateway")
    parser.add_argument("--config", type=Path, default=Path("localrouter.toml"))
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Create local configuration and a secret token")
    sub.add_parser("doctor", help="Check configured logins without generating model output")
    serve = sub.add_parser("serve", help="Run a single local API worker")
    serve.add_argument("--port", type=int, default=8787)
    serve.add_argument(
        "--host",
        action="append",
        help="Numeric bind address; repeat for loopback and a Docker bridge (default: 127.0.0.1)",
    )
    sub.add_parser("status", help="Show the configuration location and configured accounts")
    dashboard = sub.add_parser(
        "dashboard",
        help="Serve the usage dashboard (behind Cloudflare Access, or --local for loopback only)",
    )
    dashboard.add_argument("--host", default="127.0.0.1")
    dashboard.add_argument("--port", type=int, default=8788)
    dashboard.add_argument(
        "--local",
        action="store_true",
        help="No sign-in; bind and answer loopback only (for a dashboard on your own machine)",
    )
    args = parser.parse_args()
    try:
        if args.command == "dashboard":
            from .dashboard import create_dashboard_app, is_loopback

            if args.local and not is_loopback(args.host):
                raise ValueError("--local dashboards bind loopback only (e.g. 127.0.0.1)")
            app = create_dashboard_app(
                team=os.environ.get("DASHBOARD_ACCESS_TEAM", ""),
                audience=os.environ.get("DASHBOARD_ACCESS_AUD", ""),
                local=args.local,
                source_url=os.environ.get("DASHBOARD_ROUTER_URL", "http://127.0.0.1:8787"),
                token=os.environ.get("LOCALROUTER_TOKEN"),
                update_dir=os.environ.get("DASHBOARD_UPDATE_DIR"),
                extra_script=os.environ.get("DASHBOARD_EXTRA_SCRIPT") or None,
                touch_icon=os.environ.get("DASHBOARD_TOUCH_ICON") or None,
            )
            uvicorn.run(app, host=args.host, port=args.port, access_log=False, proxy_headers=False)
            return
        if args.command == "init":
            initialize(args.config)
            return
        settings = load_settings(args.config)
        if args.command == "doctor":
            raise SystemExit(asyncio.run(doctor(settings)))
        if args.command == "status":
            print(
                json.dumps(
                    {
                        "state_dir": str(settings.state_dir),
                        "accounts": [
                            {"id": a.id, "provider": a.provider, "enabled": a.enabled}
                            for a in settings.accounts
                        ],
                    },
                    indent=2,
                )
            )
            return
        logging.basicConfig(
            level=os.environ.get("LOCALROUTER_LOG_LEVEL", "INFO").upper(),
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        token = os.environ.get("LOCALROUTER_TOKEN")
        if settings.auth_mode == "token" and not token:
            token = (settings.state_dir / "token").read_text().strip()
        # Keep SQLite, native transcripts and temporary metadata private by default.
        os.umask(0o077)
        server = uvicorn.Server(
            uvicorn.Config(
                create_app(settings, token),
                access_log=False,
                workers=1,
                proxy_headers=False,
            )
        )
        with listeners(args.host or ["127.0.0.1"], args.port, settings) as sockets:
            asyncio.run(server.serve(sockets=sockets))
    except (ValueError, OSError) as exc:
        parser.exit(2, f"localrouter: {exc}\n")


if __name__ == "__main__":
    main()
