"""Stdlib-only CLI bridge: select centrally, execute locally, tee native output unchanged.

Can also supervise an opaque command (for example, an agent's isolated container). In that mode only an
access credential is copied into the caller's private directory; refresh credentials stay home.
"""

import argparse
import ctypes
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

TOKEN_KEYS = (
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "output_tokens",
)
QUOTA_KEYS = ("unifiedWindows", "rateLimitType", "utilization", "resetsAt", "status")


class BridgeError(Exception):
    pass


class Client:
    def __init__(self, base=None):
        self.base = (base or os.environ.get("LOCALROUTER_URL", "http://127.0.0.1:8787")).rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, path, data=None):
        headers = {"Content-Type": "application/json"}
        if token := os.environ.get("LOCALROUTER_TOKEN"):
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(data).encode() if data is not None else None,
            headers=headers,
        )
        try:
            with self.opener.open(request, timeout=3) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            try:
                message = json.load(exc)["error"]["message"]
            except (ValueError, KeyError, TypeError):
                message = f"HTTP {exc.code}"
            raise BridgeError(message) from None
        except (OSError, ValueError) as exc:
            raise BridgeError(f"LocalRouter is unavailable ({type(exc).__name__})") from None


def diagnostic(message):
    print("localrouter: " + message, file=sys.stderr, flush=True)


def selection_metadata(data):
    """Optional caller-owned metadata file; keep the native stdout protocol unchanged."""
    if name := os.environ.get("LOCALROUTER_SELECTION_FILE"):
        path = Path(name)
        temporary = path.with_suffix(".tmp")
        with open(temporary, "w", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
            json.dump(data, file)
        temporary.replace(path)


class Reporter:
    """Persist metadata before delivery; replay in order and deduplicate at the server."""

    def __init__(self, client, rid):
        self.client, self.rid = client, rid
        self.failed = False
        self.directory = Path(
            os.environ.get(
                "LOCALROUTER_REPORT_DIR", str(Path.home() / ".local/state/localrouter/reports")
            )
        )

    def replay(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (self.directory / ".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            for path in sorted(self.directory.glob("*.json")):
                try:
                    event = json.loads(path.read_text())
                    # Each spool belongs to its original service URL.
                    if event["base"] != self.client.base:
                        continue
                    self.client.request(event["path"], event["data"])
                    path.unlink()
                except (BridgeError, OSError, ValueError, KeyError) as exc:
                    diagnostic(f"usage replay pending: {exc}")
                    break

    def send(self, endpoint, data):
        path = None
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = self.directory / f"{time.time_ns():020d}-{self.rid}-{uuid.uuid4().hex}.json"
            with open(path, "x", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
                json.dump({"base": self.client.base, "path": endpoint, "data": data}, file)
                file.flush()
                os.fsync(file.fileno())
        except OSError:
            diagnostic("could not persist a usage report; attempting direct delivery")
        if self.failed:
            return
        try:
            self.client.request(endpoint, data)
            if path:
                path.unlink(missing_ok=True)
        except (BridgeError, OSError) as exc:
            self.failed = True
            diagnostic(f"usage delivery pending: {exc}")

    def event(self, endpoint, data):
        self.send(f"/cli/runs/{self.rid}/{endpoint}", data)


def value(args, *flags):
    for i, arg in enumerate(args):
        if arg == "--":
            break
        for flag in flags:
            if arg == flag and i + 1 < len(args):
                return args[i + 1]
            if arg.startswith(flag + "="):
                return arg[len(flag) + 1 :]
    return None


def session_id(raw):
    try:
        return str(uuid.UUID(raw)) if raw else None
    except ValueError:
        raise BridgeError("Headless resume requires an explicit session UUID") from None


def resume_account(client, session):
    """The account holding the transcript; after a failover several do, so take the newest."""
    best = None
    for account in client.request("/cli/accounts")["accounts"]:
        root = Path(account["config_dir"]) / "projects"
        for transcript in root.glob(f"*/{session}.jsonl"):
            try:
                mtime = transcript.stat().st_mtime
            except OSError:
                continue
            if best is None or mtime > best[0]:
                best = (mtime, account["id"])
    return best[1] if best else None


def copy_session(session, old_dir, new_dir):
    """Copy a conversation's transcript to the account that now runs it (its old one is out)."""
    old, new = Path(old_dir) / "projects", Path(new_dir) / "projects"
    for transcript in old.glob(f"*/{session}.jsonl"):
        target = new / transcript.parent.name
        target.mkdir(parents=True, exist_ok=True)
        shutil.copy2(transcript, target / transcript.name)
        extras = transcript.parent / session  # subagent transcripts and tool results
        if extras.is_dir():
            shutil.copytree(extras, target / session, dirs_exist_ok=True)


def copy_credential(profile, destination, minimum_ttl):
    """Copy access-only credentials, never refreshToken or an environment token override."""
    try:
        oauth = json.loads((Path(profile) / ".credentials.json").read_text())["claudeAiOauth"]
        if (
            not oauth.get("accessToken")
            or oauth.get("expiresAt", 0) / 1000 < time.time() + minimum_ttl
        ):
            raise BridgeError(
                "Selected subscription's access token expires before the errand can finish"
            )
        destination = Path(destination)
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = destination / ".credentials.json"
        # O_TRUNC would retain permissive modes on an existing file.
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w") as file:
            json.dump(
                {
                    "claudeAiOauth": {
                        key: oauth[key]
                        for key in (
                            "accessToken",
                            "expiresAt",
                            "scopes",
                            "subscriptionType",
                            "rateLimitTier",
                        )
                        if key in oauth
                    }
                },
                file,
            )
    except (OSError, ValueError, KeyError, TypeError):
        raise BridgeError("Selected subscription has no usable access credential") from None


def expired_profiles(client, minimum_ttl):
    """Before an isolated run, filter profiles whose access-only copy cannot last the run."""
    excluded = []
    for account in client.request("/cli/accounts")["accounts"]:
        try:
            oauth = json.loads((Path(account["config_dir"]) / ".credentials.json").read_text())[
                "claudeAiOauth"
            ]
            if (
                not oauth.get("accessToken")
                or oauth.get("expiresAt", 0) / 1000 < time.time() + minimum_ttl
            ):
                excluded.append(account["id"])
        except (OSError, ValueError, KeyError, TypeError):
            excluded.append(account["id"])
    return excluded


def child_env(profile, provider="claude"):
    env = {
        k: v
        for k, v in os.environ.items()
        if not (
            k.startswith("ANTHROPIC_")
            or k.startswith("CLAUDE_CODE_OAUTH_TOKEN")
            or k
            in (
                "CLAUDECODE",
                "CLAUDE_CONFIG_DIR",
                "CLAUDE_CODE_API_KEY",
                "CLAUDE_CODE_USE_BEDROCK",
                "CLAUDE_CODE_USE_VERTEX",
                "CLAUDE_CODE_USE_FOUNDRY",
            )
        )
    }
    if provider == "codex":
        for key in tuple(env):
            if key.startswith(("OPENAI_", "AZURE_OPENAI_", "CODEX_")):
                env.pop(key)
        env["CODEX_HOME"] = profile
    else:
        env["CLAUDE_CONFIG_DIR"] = profile
    return env


class Observer:
    def __init__(self, reporter, output_format):
        self.reporter, self.output_format = reporter, output_format
        self.buffer = bytearray()
        self.oversized = False
        self.sequence = 0
        self.model = None
        self.failure = None
        self.started = time.monotonic()

    def event(self, event):
        if not isinstance(event, dict):
            return
        if event.get("type") == "system" and event.get("subtype") == "init":
            self.model = event.get("model")
        elif event.get("type") == "assistant" and event.get("error") in (
            "rate_limit",
            "authentication_failed",
            "billing_error",
        ):
            self.failure = event["error"]
        elif event.get("type") == "rate_limit_event":
            data = event.get("rate_limit_info") or {}
            self.reporter.event("quota", {k: data[k] for k in QUOTA_KEYS if k in data})
        elif event.get("type") == "result":
            self.sequence += 1
            raw = event.get("usage") or {}
            # JSON output has no init event. modelUsage identifies the actual model when available.
            models = event.get("modelUsage") or {}
            model = self.model or (next(iter(models)) if len(models) == 1 else None)
            # Non-stream JSON has no assistant error event. Recognise Claude's native limit
            # message only on an unsuccessful result; never send its text to the service.
            if event.get("is_error") and (event.get("result") or "").startswith("You've hit your "):
                self.failure = "rate_limit"
            self.reporter.event(
                "result",
                {
                    "sequence": self.sequence,
                    "usage": {key: raw.get(key, 0) for key in TOKEN_KEYS},
                    "model": model,
                    "session": event.get("session_id"),
                    "error": bool(event.get("is_error") or event.get("subtype") != "success"),
                    "failure": self.failure,
                    "duration": min(
                        86400,
                        max(
                            0,
                            event.get("duration_ms", (time.monotonic() - self.started) * 1000)
                            / 1000,
                        ),
                    ),
                },
            )
            self.started = time.monotonic()
            self.failure = None

    def parse(self, raw):
        try:
            self.event(json.loads(raw))
        except (ValueError, TypeError):
            pass  # Native output is always passed through, even if it is not a JSON event.

    def feed(self, chunk):
        if self.output_format not in ("json", "stream-json"):
            return
        if self.output_format == "json":
            if len(self.buffer) + len(chunk) <= 16_000_000 and not self.oversized:
                self.buffer.extend(chunk)
            else:
                self.buffer.clear()
                self.oversized = True
            return
        for part in chunk.splitlines(keepends=True):
            if not self.oversized and len(self.buffer) + len(part) <= 2_000_000:
                self.buffer.extend(part)
            else:
                self.buffer.clear()
                self.oversized = True
            if part.endswith(b"\n"):
                if not self.oversized:
                    self.parse(self.buffer)
                self.buffer.clear()
                self.oversized = False

    def finish(self):
        if self.buffer and not self.oversized:
            self.parse(self.buffer)
        if self.oversized:
            diagnostic("native output exceeded the telemetry parser limit; output was forwarded")


class CodexObserver(Observer):
    """Count native Codex JSONL without passing prompts, answers or tool events to the router."""

    def __init__(self, reporter, output_format):
        super().__init__(reporter, output_format)
        self.session = None

    def event(self, event):
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "thread.started":
            self.session = event.get("thread_id")
        elif kind in ("turn.completed", "turn.failed"):
            raw = event.get("usage") or {}
            cached = raw.get("cached_input_tokens", 0)
            self.sequence += 1
            detail = str(event.get("error") or "").lower()
            failure = None
            if kind == "turn.failed":
                if any(mark in detail for mark in ("usage limit", "rate limit", "quota")):
                    failure = "rate_limit"
                elif any(mark in detail for mark in ("unauthorized", "log in", "login", "401")):
                    failure = "authentication_failed"
            self.reporter.event(
                "result",
                {
                    "sequence": self.sequence,
                    "usage": {
                        "input_tokens": max(0, raw.get("input_tokens", 0) - cached),
                        "cache_read_input_tokens": cached,
                        "output_tokens": raw.get("output_tokens", 0),
                    },
                    "session": self.session,
                    "error": kind == "turn.failed",
                    "failure": failure,
                    "duration": min(86400, time.monotonic() - self.started),
                },
            )
            self.started = time.monotonic()


def parent_death_signal(parent):
    # Linux: do not leave Claude running if the supervising wrapper is SIGKILLed.
    ctypes.CDLL(None).prctl(1, signal.SIGKILL)
    if os.getppid() != parent:
        os.kill(os.getpid(), signal.SIGKILL)


def execute(
    command,
    *,
    model=None,
    session=None,
    resume=None,
    output_format=None,
    project=None,
    credential_copy=None,
    minimum_ttl=0,
    provider="claude",
):
    client = Client()
    rid = str(uuid.uuid4())
    reporter = Reporter(client, rid)
    reporter.replay()
    hint = resume_account(client, resume) if resume and provider == "claude" else None
    requested = os.environ.get("LOCALROUTER_ACCOUNT")
    priority = os.environ.get("LOCALROUTER_PRIORITY", "false").lower()
    if priority not in {"true", "false", "1", "0"}:
        raise BridgeError("LOCALROUTER_PRIORITY must be true, false, 1 or 0")
    excluded = expired_profiles(client, minimum_ttl) if credential_copy else []
    if requested and requested != "auto":
        accounts = client.request(
            "/cli/accounts" + ("?provider=codex" if provider == "codex" else "")
        )["accounts"]
        if not any(a["id"] == requested and a["enabled"] for a in accounts):
            raise BridgeError("The selected account is not enabled")
        if hint and hint != requested:
            raise BridgeError("The resumed session belongs to another account")
        excluded += [a["id"] for a in accounts if a["id"] != requested]
    selected = client.request(
        "/cli/runs",
        {
            "id": rid,
            "project": project or os.environ.get("LOCALROUTER_PROJECT", "host-cli"),
            "model": model,
            "provider": provider,
            "session": session,
            "resume": resume,
            "resume_account": hint,
            "excluded": excluded,
            "priority": priority in {"true", "1"},
            "migrate": bool(
                provider == "claude"
                and resume
                and not credential_copy
                and requested in (None, "", "auto")
            ),
        },
    )
    if selected.get("migrated_from"):
        old = {a["id"]: a["config_dir"] for a in client.request("/cli/accounts")["accounts"]}
        copy_session(resume, old[selected["migrated_from"]], selected["config_dir"])
    selection_metadata({"account": selected["account"], "reason": selected["reason"]})
    started = time.monotonic()
    proc = None
    code = 1
    old_handlers = {}
    try:
        if credential_copy:
            copy_credential(selected["config_dir"], credential_copy, minimum_ttl)
        env = child_env(selected["config_dir"], provider)
        # Container execution gets its account through the private credential copy, not this env.
        if credential_copy:
            env.pop("CLAUDE_CONFIG_DIR", None)
        parent = os.getpid()
        proc = subprocess.Popen(
            command,
            env=env,
            stdout=subprocess.PIPE,
            preexec_fn=lambda: parent_death_signal(parent),
        )

        def forward(signum, frame):
            if proc.poll() is None:
                proc.send_signal(signum)

        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            old_handlers[signum] = signal.signal(signum, forward)
        observer = (CodexObserver if provider == "codex" else Observer)(reporter, output_format)
        while chunk := os.read(proc.stdout.fileno(), 65536):
            sys.stdout.buffer.write(chunk)
            sys.stdout.buffer.flush()
            observer.feed(chunk)
        code = proc.wait()
        observer.finish()
        return 128 - code if code < 0 else code
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for signum, handler in old_handlers.items():
            signal.signal(signum, handler)
        reporter.event(
            "close", {"error": code != 0, "duration": min(86400, time.monotonic() - started)}
        )


def main():
    args = sys.argv[1:]
    binary = os.environ.get("LOCALROUTER_CLAUDE_BINARY", str(Path.home() / ".local/bin/claude"))
    try:
        if any(arg in args for arg in ("--help", "-h", "--version", "-v")):
            os.execv(binary, [binary, *args])
        if "--continue" in args or "-c" in args:
            raise BridgeError(
                "Use --resume SESSION_UUID so LocalRouter can preserve account affinity"
            )
        resume = session_id(value(args, "--resume", "-r"))
        if any(arg in args for arg in ("--resume", "-r")) and not resume:
            raise BridgeError("Headless resume requires an explicit session UUID")
        return execute(
            [binary, *args],
            model=value(args, "--model"),
            session=session_id(value(args, "--session-id")),
            resume=resume,
            output_format=value(args, "--output-format"),
        )
    except (BridgeError, OSError) as exc:
        selection_metadata({"error": str(exc)})
        diagnostic(str(exc))
        return 1


def codex_main():
    """Forward native Codex arguments; the caller owns tools, sandbox and MCP configuration."""
    args = sys.argv[1:]
    binary = os.environ.get("LOCALROUTER_CODEX_BINARY", str(Path.home() / ".local/bin/codex"))
    try:
        if any(arg in args for arg in ("--help", "-h", "--version", "-V")):
            os.execv(binary, [binary, *args])
        if not args or args[0] != "exec" or "--json" not in args:
            raise BridgeError("Use exec --json for native Codex routing and usage accounting")
        resume = None
        if "resume" in args:
            i = args.index("resume")
            resume = session_id(args[i + 1] if i + 1 < len(args) else None)
            if not resume:
                raise BridgeError("Codex resume requires an explicit session UUID")
        return execute(
            [binary, *args],
            model=value(args, "--model", "-m"),
            resume=resume,
            output_format="stream-json",
            provider="codex",
        )
    except (BridgeError, OSError) as exc:
        selection_metadata({"error": str(exc)})
        diagnostic(str(exc))
        return 1


def exec_main():
    parser = argparse.ArgumentParser(description="Route and observe a container-owned Claude CLI")
    parser.add_argument("--project", required=True)
    parser.add_argument("--model")
    parser.add_argument("--credential-copy", type=Path, required=True)
    parser.add_argument("--minimum-ttl", type=float, default=0)
    parser.add_argument("--output-format", choices=("json", "stream-json"), default="json")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("a command after -- is required")
    try:
        return execute(
            command,
            model=args.model,
            project=args.project,
            credential_copy=args.credential_copy,
            minimum_ttl=args.minimum_ttl,
            output_format=args.output_format,
        )
    except (BridgeError, OSError) as exc:
        diagnostic(str(exc))
        return 1
