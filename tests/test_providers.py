import json

import pytest
from conftest import HEADERS, TOKEN, FakeAdapter, payload
from fastapi.testclient import TestClient

from localrouter import agy, codex
from localrouter.agy import AgyAdapter
from localrouter.app import create_app
from localrouter.codex import CodexAdapter
from localrouter.config import Account, Model, Settings
from localrouter.errors import GatewayError

MESSAGES = [{"role": "user", "content": "hi"}]


def make_settings(tmp_path):
    return Settings(
        state_dir=tmp_path / "state",
        accounts=[
            Account(id="c", provider="codex", config_dir=tmp_path / "codex"),
            Account(id="g", provider="agy", config_dir=tmp_path / "agy"),
        ],
        models=[
            Model(id="codex/m", provider="codex", cli_model="m"),
            Model(id="agy/m", provider="agy", cli_model="gemini-x"),
        ],
    )


async def run(adapter, settings, account, model, monkeypatch, module, events, messages=MESSAGES):
    seen = {}

    async def source(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        for event in events:
            yield event

    monkeypatch.setattr(module, "json_lines", source)
    out = [e async for e in adapter.run(account, model, messages, None)]
    return out, seen


@pytest.fixture
def codex_ok(monkeypatch):
    async def ok(*args):
        return {"method": "chatgpt"}

    monkeypatch.setattr(codex, "auth_status", ok)


@pytest.fixture
def agy_ok(monkeypatch):
    monkeypatch.setattr(agy, "auth_status", lambda account: {"method": "oauth"})


async def test_codex_uses_last_message_and_disables_tools(tmp_path, monkeypatch, codex_ok):
    settings = make_settings(tmp_path)
    events = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "narration"}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "answer"}},
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 1000, "cached_input_tokens": 900, "output_tokens": 7},
        },
    ]
    out, seen = await run(
        CodexAdapter(settings),
        settings,
        settings.accounts[0],
        settings.models[0],
        monkeypatch,
        codex,
        events,
    )
    assert out[0] == {"type": "text", "text": "answer"}
    assert out[1]["session"] == ""
    assert out[1]["usage"] == {
        "input_tokens": 100,
        "cache_read_input_tokens": 900,
        "output_tokens": 7,
    }
    argv = seen["argv"]
    for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules"):
        assert flag in argv
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert "shell_tool" in argv
    assert seen["env"]["CODEX_HOME"] == str(settings.accounts[0].config_dir)
    assert "OPENAI_API_KEY" not in seen["env"]
    assert "hi" in seen["stdin"] and "[System instructions]" in seen["stdin"]


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ("You've hit your usage limit", "rate_limit"),
        ("please log in again", "authentication_failed"),
    ],
)
async def test_codex_failures_are_classified_without_leaking(
    tmp_path, monkeypatch, codex_ok, message, code
):
    settings = make_settings(tmp_path)
    with pytest.raises(GatewayError) as error:
        await run(
            CodexAdapter(settings),
            settings,
            settings.accounts[0],
            settings.models[0],
            monkeypatch,
            codex,
            [{"type": "turn.failed", "error": {"message": message}}],
        )
    assert error.value.code == code
    assert message not in error.value.message


async def test_codex_reconnect_warning_is_not_fatal(tmp_path, monkeypatch, codex_ok):
    settings = make_settings(tmp_path)
    events = [
        {"type": "error", "message": "Reconnecting... 1/5"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
        {"type": "turn.completed", "usage": {}},
    ]
    out, _ = await run(
        CodexAdapter(settings),
        settings,
        settings.accounts[0],
        settings.models[0],
        monkeypatch,
        codex,
        events,
    )
    assert out[0]["text"] == "ok"


async def test_codex_requires_completed_turn(tmp_path, monkeypatch, codex_ok):
    settings = make_settings(tmp_path)
    with pytest.raises(GatewayError) as error:
        await run(
            CodexAdapter(settings),
            settings,
            settings.accounts[0],
            settings.models[0],
            monkeypatch,
            codex,
            [{"type": "item.completed", "item": {"type": "agent_message", "text": "partial"}}],
        )
    assert error.value.code == "missing_result"


async def test_agy_returns_final_response_in_isolated_home(tmp_path, monkeypatch, agy_ok):
    settings = make_settings(tmp_path)
    events = [
        {"event": "init", "init": {}},
        {
            "event": "result",
            "result": {
                "status": "SUCCESS",
                "response": "pong\n",
                "usage": {"input_tokens": 50, "output_tokens": 1, "thinking_tokens": 2},
            },
        },
    ]
    out, seen = await run(
        AgyAdapter(settings),
        settings,
        settings.accounts[1],
        settings.models[1],
        monkeypatch,
        agy,
        events,
    )
    assert out[0] == {"type": "text", "text": "pong"}
    assert out[1]["usage"]["output_tokens"] == 3
    assert seen["env"]["HOME"] == str(settings.accounts[1].config_dir)
    assert "gemini-x" in seen["argv"]
    assert "--disable-slash-commands" in seen["argv"]
    assert any(a.startswith("--prompt=") and "hi" in a for a in seen["argv"])


async def test_agy_empty_result_and_failures(tmp_path, monkeypatch, agy_ok):
    settings = make_settings(tmp_path)
    for result, code in (
        ({"status": "SUCCESS", "response": ""}, "provider_error"),
        ({"status": "ERROR", "error": "RESOURCE_EXHAUSTED quota"}, "rate_limit"),
    ):
        with pytest.raises(GatewayError) as error:
            await run(
                AgyAdapter(settings),
                settings,
                settings.accounts[1],
                settings.models[1],
                monkeypatch,
                agy,
                [{"event": "result", "result": result}],
            )
        assert error.value.code == code


async def test_agy_rejects_oversized_prompt(tmp_path, monkeypatch, agy_ok):
    settings = make_settings(tmp_path)
    big = [{"role": "user", "content": "x" * 120_000}]
    with pytest.raises(GatewayError) as error:
        await run(
            AgyAdapter(settings),
            settings,
            settings.accounts[1],
            settings.models[1],
            monkeypatch,
            agy,
            [],
            big,
        )
    assert error.value.status == 413


def test_agy_auth_needs_token_file(tmp_path):
    account = Account(id="g", provider="agy", config_dir=tmp_path)
    with pytest.raises(GatewayError):
        agy.auth_status(account)
    directory = agy.state_dir(account)
    directory.mkdir(parents=True)
    (directory / "antigravity-oauth-token").write_text(
        json.dumps({"token": {"access_token": "x"}, "auth_method": "oauth"})
    )
    assert agy.auth_status(account) == {"method": "oauth"}


def test_requests_route_to_their_own_provider(tmp_path):
    settings = make_settings(tmp_path)
    adapter = FakeAdapter()
    with TestClient(create_app(settings, TOKEN, adapter)) as client:
        for model, label in (("codex/m", "OpenAI"), ("agy/m", "Antigravity")):
            response = client.post(
                "/v1/chat/completions", headers=HEADERS, json=payload(model=model)
            )
            assert response.status_code == 200
            assert response.json()["provider"] == label
        accounts = [call[0] for call in adapter.calls]
        assert accounts == ["c", "g"]
        ids = {m["id"] for m in client.get("/v1/models", headers=HEADERS).json()["data"]}
        assert ids == {"codex/m", "agy/m"}


def test_guide_is_served_with_live_models(client, settings, tmp_path):
    for path in ("/", "/llms.txt"):
        response = client.get(path, headers=HEADERS)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/markdown")
        assert "claude/test" in response.text
    settings.guide_file = tmp_path / "guide.md"
    settings.guide_file.write_text("# Custom guide\n")
    text = client.get("/", headers=HEADERS).text
    assert text.startswith("# Custom guide") and "Live configuration" in text
    settings.guide_file = tmp_path / "missing.md"
    assert "LocalRouter" in client.get("/", headers=HEADERS).text


def test_guide_requires_auth_in_token_mode(client):
    assert client.get("/").status_code == 401
