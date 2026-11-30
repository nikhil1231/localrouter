import json
import os
import signal
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import HEADERS, TOKEN

from localrouter.cli_bridge import (
    CodexObserver,
    Observer,
    Reporter,
    copy_credential,
    copy_session,
    resume_account,
)
from localrouter.config import Account

BIN = Path(__file__).resolve().parents[1] / "bin"


def test_codex_host_bridge_forwards_tools_and_counts_native_tokens(bridge_server, client, tmp_path):
    profile = tmp_path / "codex-host"
    client.app.state.service.settings.accounts.append(
        Account(
            id="codex",
            provider="codex",
            config_dir=tmp_path / "container-codex",
            cli_config_dir=profile,
        )
    )
    session = str(uuid.uuid4())
    native = tmp_path / "native-codex"
    native.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path(os.environ["CAPTURE"]).write_text(json.dumps({"argv":sys.argv[1:], "cwd":os.getcwd(),
    "profile":os.environ.get("CODEX_HOME"), "prompt":sys.stdin.read(),
    "key":os.environ.get("OPENAI_API_KEY"), "provider":os.environ.get("CODEX_MODEL_PROVIDER")}))
print(json.dumps({"type":"thread.started","thread_id":os.environ["SESSION"]}))
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"native answer"}}))
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":100,"cached_input_tokens":70,"output_tokens":9}}))
""")
    native.chmod(0o755)
    env = {
        **os.environ,
        "LOCALROUTER_URL": bridge_server,
        "LOCALROUTER_TOKEN": TOKEN,
        "LOCALROUTER_CODEX_BINARY": str(native),
        "LOCALROUTER_REPORT_DIR": str(tmp_path / "reports"),
        "LOCALROUTER_PROJECT": "my-agent/build/reply",
        "SESSION": session,
        "CAPTURE": str(tmp_path / "capture"),
        "OPENAI_API_KEY": "must-not-reach-codex",
        "CODEX_MODEL_PROVIDER": "must-not-reach-codex",
    }
    args = [
        "exec",
        "--json",
        "--ignore-user-config",
        "--sandbox",
        "read-only",
        "-m",
        "test",
        "-c",
        'mcp_servers.my-agent={command="python3",args=["-m","my-agent.agent_tools"]}',
        "-",
    ]
    result = subprocess.run(
        [BIN / "localrouter-codex", *args],
        input=b"literal $() `prompt`",
        cwd=tmp_path,
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    captured = json.loads((tmp_path / "capture").read_text())
    assert captured == {
        "argv": args,
        "cwd": str(tmp_path),
        "profile": str(profile),
        "prompt": "literal $() `prompt`",
        "key": None,
        "provider": None,
    }
    rows = client.get(
        "/admin/usage?project=my-agent/build/reply&by=project,model,account", headers=HEADERS
    ).json()["rows"]
    assert len(rows) == 1 and rows[0]["model"] == "codex/test" and rows[0]["account"] == "codex"
    assert rows[0]["total_tokens"] == 109 and rows[0]["requests"] == 1
    # Native JSONL is forwarded unchanged; the control plane receives no answer or tool input.
    assert json.loads(result.stdout.splitlines()[1])["item"]["text"] == "native answer"
    resumed = start(client, provider="codex", resume=session)
    assert resumed.status_code == 200 and resumed.json()["account"] == "codex"
    assert start(client, resume=session).status_code == 409
    profiles = client.get("/cli/accounts?provider=codex", headers=HEADERS).json()["accounts"]
    assert profiles == [{"id": "codex", "enabled": True, "config_dir": str(profile)}]


def test_codex_observer_reports_failure_without_sending_error_text():
    events = []

    class Report:
        def event(self, name, data):
            events.append((name, data))

    observer = CodexObserver(Report(), "stream-json")
    observer.event(
        {"type": "turn.failed", "error": {"message": "You reached your usage limit: PRIVATE"}}
    )
    assert events[0][1]["failure"] == "rate_limit" and events[0][1]["error"]
    assert "PRIVATE" not in json.dumps(events)


def test_codex_host_routing_preserves_reserves(client, tmp_path):
    client.app.state.service.settings.accounts.append(
        Account(id="codex", provider="codex", config_dir=tmp_path / "codex")
    )
    client.app.state.service.store.observe("codex", "seven_day", 91, time.time() + 600, "test")
    assert start(client, provider="codex").status_code == 503
    assert start(client, provider="codex", priority=True).json()["account"] == "codex"


def start(client, **kwargs):
    return client.post(
        "/cli/runs",
        headers=HEADERS,
        json={
            "id": str(uuid.uuid4()),
            "project": "my-agent",
            "model": "test",
            **kwargs,
        },
    )


def test_cli_affinity_forks_and_unavailable_account(client):
    session, fork = str(uuid.uuid4()), str(uuid.uuid4())
    first = start(client, session=session).json()
    assert first["account"] == "a"
    second = start(client, resume=session, session=fork).json()
    assert second["account"] == first["account"]
    assert start(client, resume=fork).json()["account"] == "a"
    service = client.app.state.service
    service.store.observe("a", "five_hour", 100, time.time() + 600, "test")
    assert start(client).json()["account"] == "b"
    blocked = start(client, resume=session)
    assert blocked.status_code == 503
    assert blocked.json()["error"]["metadata"]["error_type"] == "session_account_unavailable"


def test_cli_session_moves_to_a_free_account_when_asked(client):
    session = str(uuid.uuid4())
    assert start(client, session=session).json()["account"] == "a"
    client.app.state.service.store.observe("a", "seven_day", 100, time.time() + 600, "test")
    moved = start(client, resume=session, migrate=True).json()
    assert (moved["account"], moved["migrated_from"]) == ("b", "a")
    # the session now belongs to b: later turns stay there without migrating again
    again = start(client, resume=session, migrate=True).json()
    assert (again["account"], again["migrated_from"]) == ("b", None)


def test_copy_session_brings_transcript_and_subagents(tmp_path):
    session = str(uuid.uuid4())
    old, new = tmp_path / "old", tmp_path / "new"
    folder = old / "projects" / "-home-x"
    (folder / session).mkdir(parents=True)
    (folder / f"{session}.jsonl").write_text("{}\n")
    (folder / session / "sub.jsonl").write_text("{}\n")
    copy_session(session, old, new)
    assert (new / "projects" / "-home-x" / f"{session}.jsonl").read_text() == "{}\n"
    assert (new / "projects" / "-home-x" / session / "sub.jsonl").exists()


def test_resume_account_prefers_newest_copy_after_failover(tmp_path):
    session = str(uuid.uuid4())
    old, new = tmp_path / "old", tmp_path / "new"
    transcript = old / "projects" / "proj" / f"{session}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("{}\n")
    (new / "projects").mkdir(parents=True)
    copy_session(session, old, new)
    copied = new / "projects" / "proj" / f"{session}.jsonl"
    with copied.open("a") as file:
        file.write("{}\n")
    os.utime(copied, (time.time() + 10, time.time() + 10))

    class Client:
        def request(self, path):
            return {
                "accounts": [
                    {"id": "old", "config_dir": str(old)},
                    {"id": "new", "config_dir": str(new)},
                ]
            }

    assert resume_account(Client(), session) == "new"


def test_cli_legacy_resume_and_unknown_session(client):
    session = str(uuid.uuid4())
    assert start(client, resume=session).status_code == 409
    assert start(client, resume=session, resume_account="b").json()["account"] == "b"
    assert start(client, resume=session).json()["account"] == "b"
    assert client.get("/cli/accounts").status_code == 401


def test_cli_rate_limit_failure_cools_down_account(client):
    row = start(client).json()
    response = client.post(
        f"/cli/runs/{row['id']}/result",
        headers=HEADERS,
        json={
            "sequence": 1,
            "error": True,
            "failure": "rate_limit",
        },
    )
    assert response.status_code == 200
    assert client.app.state.service.store.account_state("a")["cooldown"] > time.time()
    assert start(client).json()["account"] == "b"


def test_cli_usage_reports_are_ordered_idempotent_and_private(client):
    run = start(client).json()
    endpoint = f"/cli/runs/{run['id']}"
    result = {
        "sequence": 1,
        "usage": {
            "input_tokens": 5,
            "cache_read_input_tokens": 20,
            "cache_creation_input_tokens": 3,
            "output_tokens": 2,
        },
        "duration": 0.5,
    }
    assert (
        client.post(
            endpoint + "/result", headers=HEADERS, json={**result, "sequence": 2}
        ).status_code
        == 409
    )
    for _ in range(2):
        assert client.post(endpoint + "/result", headers=HEADERS, json=result).status_code == 200
    quota = {"unifiedWindows": {"five_hour": {"utilization": 0.31, "resetsAt": time.time() + 600}}}
    assert client.post(endpoint + "/quota", headers=HEADERS, json=quota).status_code == 200
    assert client.app.state.service.store.quotas("a")[0]["used"] == 31
    assert (
        client.post(
            endpoint + "/result", headers=HEADERS, json={**result, "prompt": "private"}
        ).status_code
        == 400
    )
    assert client.post(endpoint + "/close", headers=HEADERS, json={}).status_code == 200
    assert (
        client.post(
            endpoint + "/result", headers=HEADERS, json={**result, "sequence": 2}
        ).status_code
        == 409
    )
    rows = client.get("/admin/usage?project=my-agent", headers=HEADERS).json()["rows"]
    assert rows[0]["requests"] == 1 and rows[0]["total_tokens"] == 30


@pytest.fixture
def bridge_server(client):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.reply("GET")

        def do_POST(self):
            self.reply("POST")

        def reply(self, method):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            response = client.request(
                method,
                self.path,
                content=body,
                headers={
                    "Authorization": self.headers.get("Authorization", ""),
                    "Content-Type": "application/json",
                },
            )
            self.send_response(response.status_code)
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.fixture
def native(tmp_path, settings):
    script = tmp_path / "native-claude"
    script.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path(os.environ["CAPTURE"]).write_text(json.dumps({
    "argv": sys.argv[1:], "cwd": os.getcwd(), "profile": os.environ.get("CLAUDE_CONFIG_DIR"),
    "has_key": "ANTHROPIC_API_KEY" in os.environ, "has_override": "CLAUDE_CODE_OAUTH_TOKEN" in os.environ,
}))
session = os.environ["SESSION"]
result = {"type":"result", "subtype":"success", "session_id":session,
          "result":"native ✓", "usage":{"input_tokens":7,"output_tokens":2}}
print("native stderr", file=sys.stderr, flush=True)
if "--input-format" in sys.argv:
    print(json.dumps({"type":"system","subtype":"init","model":"test"}), flush=True)
    for line in sys.stdin:
        print(json.dumps(result), flush=True)
else:
    print(json.dumps(result), flush=True)
""")
    script.chmod(0o755)
    settings.accounts[0].cli_config_dir = tmp_path / "host-a"
    settings.accounts[1].cli_config_dir = tmp_path / "host-b"
    return script


def environment(tmp_path, url, native):
    return {
        **os.environ,
        "LOCALROUTER_URL": url,
        "LOCALROUTER_TOKEN": TOKEN,
        "LOCALROUTER_CLAUDE_BINARY": str(native),
        "LOCALROUTER_PROJECT": "my-agent",
        "LOCALROUTER_REPORT_DIR": str(tmp_path / "reports"),
        "CAPTURE": str(tmp_path / "capture.json"),
        "SESSION": str(uuid.uuid4()),
        "ANTHROPIC_API_KEY": "must-not-reach-claude",
        "CLAUDE_CODE_OAUTH_TOKEN": "override",
    }


def test_wrapper_forwards_native_arguments_output_and_environment(
    bridge_server, client, native, tmp_path
):
    env = environment(tmp_path, bridge_server, native)
    args = [
        "-p",
        "literal $() `prompt` ✓",
        "--output-format",
        "json",
        "--model=test",
        "--effort",
        "high",
        "--settings",
        "relative/settings.json",
        "--strict-mcp-config",
        "--tools",
        "Read,Bash",
        "--json-schema",
        '{"type":"object"}',
        "--some-future-flag",
        "untouched",
    ]
    result = subprocess.run(
        [BIN / "localrouter-claude", *args], env=env, cwd=tmp_path, capture_output=True, timeout=15
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == b"native stderr\n"
    assert json.loads(result.stdout)["result"] == "native ✓"
    captured = json.loads((tmp_path / "capture.json").read_text())
    assert captured["argv"] == args and captured["cwd"] == str(tmp_path)
    assert captured["profile"].endswith("host-a")
    assert not captured["has_key"] and not captured["has_override"]
    usage = client.get("/admin/usage?project=my-agent", headers=HEADERS).json()["rows"][0]
    assert usage["requests"] == 1 and usage["total_tokens"] == 9


def test_wrapper_keeps_one_process_for_multiple_streamed_turns(
    bridge_server, client, native, tmp_path
):
    env = environment(tmp_path, bridge_server, native)
    result = subprocess.run(
        [
            BIN / "localrouter-claude",
            "-p",
            "--output-format",
            "stream-json",
            "--input-format",
            "stream-json",
            "--model",
            "test",
        ],
        env=env,
        input=b'{"type":"user","message":{"content":"first"}}\n'
        b'{"type":"user","message":{"content":"second"}}\n',
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    events = [json.loads(line) for line in result.stdout.splitlines()]
    assert [e["type"] for e in events] == ["system", "result", "result"]
    usage = client.get("/admin/usage?project=my-agent", headers=HEADERS).json()["rows"][0]
    assert usage["requests"] == 2 and usage["total_tokens"] == 18


def test_explicit_account_and_private_selection_metadata(bridge_server, client, native, tmp_path):
    env = environment(tmp_path, bridge_server, native)
    metadata = tmp_path / "selection.json"
    env.update(LOCALROUTER_ACCOUNT="b", LOCALROUTER_SELECTION_FILE=str(metadata))
    result = subprocess.run(
        [BIN / "localrouter-claude", "-p", "hi", "--output-format", "json"],
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / "capture.json").read_text())["profile"].endswith("host-b")
    assert json.loads(metadata.read_text())["account"] == "b"
    assert metadata.stat().st_mode & 0o777 == 0o600
    assert "config_dir" not in metadata.read_text()
    assert json.loads(result.stdout)["type"] == "result"


def test_unknown_explicit_account_reports_failure_without_starting_claude(
    bridge_server, native, tmp_path
):
    env = environment(tmp_path, bridge_server, native)
    metadata = tmp_path / "selection.json"
    env.update(LOCALROUTER_ACCOUNT="missing", LOCALROUTER_SELECTION_FILE=str(metadata))
    result = subprocess.run(
        [BIN / "localrouter-claude", "-p", "hi"],
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 1
    assert json.loads(metadata.read_text())["error"] == "The selected account is not enabled"
    assert not (tmp_path / "capture.json").exists()


def test_legacy_session_is_found_in_host_profile(bridge_server, client, native, tmp_path, settings):
    env = environment(tmp_path, bridge_server, native)
    transcript = (
        settings.accounts[1].cli_config_dir / "projects" / "project" / (env["SESSION"] + ".jsonl")
    )
    transcript.parent.mkdir(parents=True)
    transcript.touch()
    result = subprocess.run(
        [
            BIN / "localrouter-claude",
            "-p",
            "continue",
            "--output-format",
            "json",
            "--resume",
            env["SESSION"],
        ],
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / "capture.json").read_text())["profile"].endswith("host-b")


def test_container_command_gets_access_only_copy_and_usage(
    bridge_server, client, native, tmp_path, settings
):
    env = environment(tmp_path, bridge_server, native)
    destination = tmp_path / "container-config"
    for account, ttl in zip(settings.accounts, (30, 3600)):
        account.cli_config_dir.mkdir()
        (account.cli_config_dir / ".credentials.json").write_text(
            json.dumps(
                {
                    "claudeAiOauth": {
                        "accessToken": account.id,
                        "refreshToken": "never-copy",
                        "expiresAt": (time.time() + ttl) * 1000,
                        "scopes": ["user:inference"],
                        "subscriptionType": "max",
                    }
                }
            )
        )
    result = subprocess.run(
        [
            BIN / "localrouter-exec",
            "--project",
            "my-agent",
            "--model",
            "test",
            "--credential-copy",
            destination,
            "--minimum-ttl",
            "300",
            "--",
            native,
            "-p",
            "hi",
            "--output-format",
            "json",
        ],
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    copied = json.loads((destination / ".credentials.json").read_text())["claudeAiOauth"]
    assert copied["accessToken"] == "b" and "refreshToken" not in copied
    assert (destination / ".credentials.json").stat().st_mode & 0o777 == 0o600
    captured = json.loads((tmp_path / "capture.json").read_text())
    assert captured["profile"] is None and not captured["has_override"]
    assert (
        client.get("/admin/usage?by=account", headers=HEADERS).json()["rows"][0]["account"] == "b"
    )


def test_failed_command_preserves_exit_code(bridge_server, client, native, tmp_path):
    native.write_text(
        '#!/usr/bin/env python3\nimport sys\nprint("failure",file=sys.stderr)\nsys.exit(7)\n'
    )
    result = subprocess.run(
        [BIN / "localrouter-claude", "-p", "hi"],
        env=environment(tmp_path, bridge_server, native),
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 7 and result.stderr == b"failure\n"
    assert client.get("/admin/usage", headers=HEADERS).json()["rows"][0]["errors"] == 1


def test_usage_spool_replays_without_prompt_or_double_count(client, tmp_path, monkeypatch):
    rid = start(client).json()["id"]

    class Client:
        base = "test-service"
        broken = True

        def request(self, path, data):
            from localrouter.cli_bridge import BridgeError

            if self.broken:
                raise BridgeError("offline")
            response = client.post(path, headers=HEADERS, json=data)
            assert response.status_code == 200, response.text

    transport = Client()
    monkeypatch.setenv("LOCALROUTER_REPORT_DIR", str(tmp_path / "reports"))
    reporter = Reporter(transport, rid)
    observer = Observer(reporter, "stream-json")
    event = {
        "type": "result",
        "subtype": "success",
        "result": "private response",
        "usage": {"output_tokens": 8},
    }
    raw = (json.dumps(event) + "\n").encode()
    for byte in raw:
        observer.feed(bytes([byte]))
    reporter.event("close", {"error": False})
    pending = list(reporter.directory.glob("*.json"))
    assert len(pending) == 2
    assert all("private response" not in p.read_text() for p in pending)
    transport.broken = False
    reporter.replay()
    reporter.replay()
    assert not list(reporter.directory.glob("*.json"))
    assert client.get("/admin/usage", headers=HEADERS).json()["rows"][0]["output"] == 8


def test_expired_copy_never_writes_refresh_token(tmp_path):
    from localrouter.cli_bridge import BridgeError

    (tmp_path / ".credentials.json").write_text(
        json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "expired",
                    "refreshToken": "private",
                    "expiresAt": 1,
                }
            }
        )
    )
    with pytest.raises(BridgeError, match="expires"):
        copy_credential(tmp_path, tmp_path / "copy", 60)
    assert not (tmp_path / "copy").exists()


def test_wrapper_forwards_termination_and_reaps_claude(bridge_server, native, tmp_path):
    native.write_text("""#!/usr/bin/env python3
import os,time
from pathlib import Path
Path(os.environ["CAPTURE"]).write_text(str(os.getpid()))
time.sleep(60)
""")
    proc = subprocess.Popen(
        [BIN / "localrouter-claude", "-p", "hi"],
        env=environment(tmp_path, bridge_server, native),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 5
        while not (tmp_path / "capture.json").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        pid = int((tmp_path / "capture.json").read_text())
        proc.terminate()
        _, err = proc.communicate(timeout=10)
        assert proc.returncode == 143, err
        assert not Path(f"/proc/{pid}").exists()
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate(timeout=3)


@pytest.mark.parametrize("priority,expected", [("false", 1), ("true", 0), ("1", 0), ("invalid", 1)])
def test_wrapper_priority_reserve(bridge_server, client, native, tmp_path, priority, expected):
    for account in ("a", "b"):
        client.app.state.service.store.observe(account, "five_hour", 95, time.time() + 600, "test")
    env = environment(tmp_path, bridge_server, native)
    env["LOCALROUTER_PRIORITY"] = priority
    result = subprocess.run(
        [BIN / "localrouter-claude", "-p", "hi", "--output-format", "json"],
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == expected, result.stderr
    assert (tmp_path / "capture.json").exists() == (expected == 0)
    if priority == "invalid":
        assert b"LOCALROUTER_PRIORITY must be" in result.stderr
