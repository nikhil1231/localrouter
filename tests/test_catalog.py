import asyncio
import os
import sys

import pytest
from conftest import HEADERS, TOKEN, FakeAdapter, payload
from fastapi.testclient import TestClient

from localrouter import catalog
from localrouter.app import create_app
from localrouter.catalog import ModelCatalog, claude_models, discover, model
from localrouter.config import Account


def test_discovered_models_are_listed_documented_and_routable(settings, monkeypatch):
    settings.discover_models = True
    settings.accounts += [
        Account(id="c", provider="codex", config_dir=settings.state_dir / "c"),
        Account(id="g", provider="agy", config_dir=settings.state_dir / "g"),
        Account(id="off", provider="agy", config_dir=settings.state_dir / "off", enabled=False),
    ]
    called = []

    async def lookup(config, account):
        called.append(account.id)
        # Only b advertises this Claude model; a must never receive its requests.
        return [model(account.provider, "new" if account.id != "a" else "other")]

    monkeypatch.setattr(catalog, "discover", lookup)
    adapter = FakeAdapter()
    with TestClient(create_app(settings, TOKEN, adapter)) as client:
        first = client.get("/v1/models", headers=HEADERS).json()
        assert first == client.get("/api/v1/models", headers=HEADERS).json()
        ids = {m["id"] for m in first["data"]}
        assert ids == {
            "claude/test",
            "codex/test",
            "claude/new",
            "claude/other",
            "codex/new",
            "agy/new",
        }
        guide = client.get("/", headers=HEADERS).text
        for name in ids:
            assert f"`{name}`" in guide
            response = client.post(
                "/v1/chat/completions", headers=HEADERS, json=payload(model=name)
            )
            assert response.status_code == 200
        assert next(call for call in adapter.calls if call[1] == "claude/new")[0] == "b"
    assert called == ["a", "b", "c", "g"]


async def test_refresh_merges_accounts_preserves_overrides_and_recovers(settings, monkeypatch):
    configured = settings.models[0]
    configured.context_length = 1234
    generation = 0

    async def lookup(config, account):
        if generation == 1 and account.id == "a":
            raise ValueError("private CLI output")
        if generation == 2 and account.id == "a":
            return []
        return [model("claude", "test"), model("claude", f"m{generation}")]

    monkeypatch.setattr(catalog, "discover", lookup)
    source = ModelCatalog(settings)
    await source.refresh()
    assert settings.models[0] is configured
    assert settings.models[0].context_length == 1234
    assert settings.models[-1].accounts == ["a", "b"]
    generation = 1
    await source.refresh()
    assert {m.id: m.accounts for m in settings.models[2:]} == {
        "claude/m0": ["a"],
        "claude/m1": ["b"],
    }
    generation = 2
    await source.refresh()
    assert {m.id: m.accounts for m in settings.models[2:]} == {
        "claude/m0": ["a"],
        "claude/m2": ["b"],
    }
    generation = 3
    await source.refresh()
    assert settings.models[-1].id == "claude/m3"
    assert settings.models[-1].accounts == ["a", "b"]
    assert len(settings.models) == 3


def test_claude_aliases_resolve_to_exact_canonical_models():
    entries = claude_models(
        [
            {"value": "default", "resolvedModel": "claude-opus-5-5"},
            {"value": "opus", "resolvedModel": "claude-opus-5-5"},
            {"value": "haiku", "resolvedModel": "claude-haiku-5-5"},
            {"value": "claude-haiku-4-5-20251001"},
            {"value": "sonnet"},
        ]
    )
    mapping = {m.id: m.cli_model for m in entries}
    assert mapping == {
        "anthropic/claude-opus-5.5": "claude-opus-5-5",
        "claude/default": "claude-opus-5-5",
        "claude/opus": "opus",
        "anthropic/claude-haiku-5.5": "claude-haiku-5-5",
        "claude/haiku": "haiku",
        "anthropic/claude-haiku-4.5-20251001": "claude-haiku-4-5-20251001",
        "claude/sonnet": "sonnet",
    }


def executable(tmp_path, source):
    path = tmp_path / "cli"
    path.write_text(f"#!{sys.executable}\n" + source)
    path.chmod(0o700)
    return str(path)


async def test_codex_protocol_pagination_includes_hidden_models(settings, tmp_path):
    settings.codex_binary = executable(
        tmp_path,
        """
import json, os, sys
assert os.environ['CODEX_HOME'].endswith('/b')
for line in sys.stdin:
    message = json.loads(line)
    if message['method'] == 'initialize':
        result = {}
    elif message['method'] == 'model/list':
        assert message['params']['includeHidden'] is True
        cursor = message['params']['cursor']
        result = {'data': [{'model': 'hidden' if cursor else 'new'}],
                  'nextCursor': None if cursor else 'page2'}
    else:
        continue
    print(json.dumps({'method': 'notification'}), flush=True)
    print(json.dumps({'id': message['id'], 'result': result}), flush=True)
""",
    )
    account = settings.accounts[1].model_copy(update={"provider": "codex"})
    assert [m.id for m in await discover(settings, account)] == ["codex/new", "codex/hidden"]


async def test_claude_control_protocol_does_not_send_a_prompt(settings, tmp_path):
    settings.claude_binary = executable(
        tmp_path,
        """
import json, os, sys
assert os.environ['CLAUDE_CONFIG_DIR'].endswith('/a')
assert 'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC' not in os.environ
assert '--tools' in sys.argv and sys.argv[sys.argv.index('--tools') + 1] == ''
request = json.loads(sys.stdin.readline())
assert request['type'] == 'control_request'
assert request['request'] == {'subtype': 'initialize'}
print(json.dumps({'type': 'control_response', 'response': {
    'request_id': request['request_id'], 'subtype': 'success',
    'response': {'models': [{'value': 'haiku', 'resolvedModel': 'claude-haiku-5-5'}]}}}),
    flush=True)
sys.stdin.read()
""",
    )
    assert {m.id for m in await discover(settings, settings.accounts[0])} == {
        "claude/haiku",
        "anthropic/claude-haiku-5.5",
    }


async def test_agy_model_command_uses_account_home(settings, tmp_path):
    settings.agy_binary = executable(
        tmp_path,
        """
import os, sys
assert sys.argv[1:] == ['models']
assert os.environ['HOME'].endswith('/a')
print('Fetching available models...')
import time
sys.stdout.flush()
time.sleep(0.05)
print('gemini-new-high\\tGemini New (High)')
print('claude-new\\tClaude New')
""",
    )
    account = settings.accounts[0].model_copy(update={"provider": "agy"})
    assert [m.id for m in await discover(settings, account)] == [
        "agy/gemini-new-high",
        "agy/claude-new",
    ]


async def test_discovery_timeout_reaps_cli(settings, tmp_path, monkeypatch):
    pid_file = tmp_path / "pid"
    settings.claude_binary = executable(
        tmp_path,
        f"""
import os, pathlib, time
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))
time.sleep(60)
""",
    )
    monkeypatch.setattr(catalog, "DISCOVERY_TIMEOUT", 0.3)
    with pytest.raises(TimeoutError):
        await discover(settings, settings.accounts[0])
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


async def test_background_refresh_and_shutdown(settings, monkeypatch):
    settings.discover_models = True
    settings.model_refresh_interval = 0.01
    refreshed = asyncio.Event()

    async def lookup(config, account):
        refreshed.set()
        return [model("claude", "new")]

    monkeypatch.setattr(catalog, "discover", lookup)
    source = ModelCatalog(settings)
    task = asyncio.create_task(source.run())
    try:
        await asyncio.wait_for(refreshed.wait(), 1)
        assert any(m.id == "claude/new" for m in settings.models)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()
