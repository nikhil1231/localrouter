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
        discover_models=False,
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


async def run(
    adapter, settings, account, model, monkeypatch, module, events, messages=MESSAGES, **kwargs
):
    seen = {}

    async def source(argv, **kwargs_inner):
        seen.update(argv=argv, **kwargs_inner)
        for event in events:
            yield event

    monkeypatch.setattr(module, "json_lines", source)
    out = [e async for e in adapter.run(account, model, messages, None, **kwargs)]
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


async def test_codex_exec_mode_enables_execution_and_cwd(tmp_path, monkeypatch, codex_ok):
    settings = make_settings(tmp_path)
    events = [
        {"type": "thread.started", "thread_id": "t"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "executed"}},
        {"type": "turn.completed", "usage": {}},
    ]
    custom_cwd = tmp_path / "custom_workdir"
    custom_cwd.mkdir()
    out, seen = await run(
        CodexAdapter(settings),
        settings,
        settings.accounts[0],
        settings.models[0],
        monkeypatch,
        codex,
        events,
        exec_mode=True,
        cwd=str(custom_cwd),
    )
    assert out[0] == {"type": "text", "text": "executed"}
    argv = seen["argv"]
    assert "--dangerously-bypass-approvals-and-sandbox" in argv
    assert "--sandbox" not in argv
    assert "--disable" not in argv
    assert "web_search=disabled" not in " ".join(argv)
    assert seen["cwd"] == custom_cwd


async def test_codex_exec_mode_rejects_missing_cwd(tmp_path, monkeypatch, codex_ok):
    settings = make_settings(tmp_path)
    with pytest.raises(GatewayError) as exc:
        await run(
            CodexAdapter(settings),
            settings,
            settings.accounts[0],
            settings.models[0],
            monkeypatch,
            codex,
            [],
            exec_mode=True,
            cwd=str(tmp_path / "nonexistent"),
        )
    assert exc.value.status == 400
    assert exc.value.code == "invalid_cwd"


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ("You've hit your usage limit", "rate_limit"),
        ("please log in again", "authentication_failed"),
    ],
)
async def test_codex_failures_are_classified_with_their_reason(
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
    # The client is told what Codex said, e.g. when the limit resets.
    assert error.value.message == f"Codex reported {code}: {message}"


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


def test_auto_fallback_from_claude_to_codex(tmp_path):
    settings = Settings(
        discover_models=False,
        state_dir=tmp_path / "state",
        accounts=[
            Account(id="claude-1", provider="claude", config_dir=tmp_path / "claude-1"),
            Account(id="claude-2", provider="claude", config_dir=tmp_path / "claude-2"),
            Account(id="codex-1", provider="codex", config_dir=tmp_path / "codex-1"),
        ],
        models=[
            Model(id="claude/sonnet", provider="claude", cli_model="sonnet"),
            Model(id="codex/gpt-6-astra", provider="codex", cli_model="gpt-6-astra"),
        ],
    )
    adapter = FakeAdapter()
    adapter.failures["claude-1"] = GatewayError("rate_limit", "exhausted", 503)
    adapter.failures["claude-2"] = GatewayError("rate_limit", "exhausted", 503)

    with TestClient(create_app(settings, TOKEN, adapter)) as client:
        # Without auto_fallback: fails with 503 accounts_unavailable
        res_no_fallback = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json=payload(model="claude/sonnet", auto_fallback=False),
        )
        assert res_no_fallback.status_code == 503
        assert res_no_fallback.json()["error"]["metadata"]["error_type"] == "accounts_unavailable"

        # With auto_fallback=True: falls back to codex
        res_fallback = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json=payload(model="claude/sonnet", auto_fallback=True),
        )
        assert res_fallback.status_code == 200
        data = res_fallback.json()
        assert data["model"] == "codex/gpt-6-astra"
        assert data["provider"] == "OpenAI"
        assert res_fallback.headers["X-Account-ID"] == "codex-1"
        assert res_fallback.headers["X-Fallback-From"] == "claude/sonnet"
        assert "fallback_claude_exhausted" in res_fallback.headers["X-Routing-Reason"]
        assert res_fallback.headers["X-LocalRouter-Mode"] == "text"


def test_auto_fallback_with_fallback_to_codex_param(tmp_path):
    settings = Settings(
        discover_models=False,
        state_dir=tmp_path / "state",
        accounts=[
            Account(id="claude-1", provider="claude", config_dir=tmp_path / "claude-1"),
            Account(id="codex-1", provider="codex", config_dir=tmp_path / "codex-1"),
        ],
        models=[
            Model(id="claude/sonnet", provider="claude", cli_model="sonnet"),
            Model(id="codex/gpt-6-astra", provider="codex", cli_model="gpt-6-astra"),
        ],
    )
    adapter = FakeAdapter()
    adapter.failures["claude-1"] = GatewayError("rate_limit", "exhausted", 503)

    with TestClient(create_app(settings, TOKEN, adapter)) as client:
        res = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json=payload(model="claude/sonnet", fallback_to_codex=True),
        )
        assert res.status_code == 200
        assert res.json()["model"] == "codex/gpt-6-astra"
        assert res.headers["X-Fallback-From"] == "claude/sonnet"


def test_call_params_mode_and_exec(tmp_path):
    settings = Settings(
        discover_models=False,
        state_dir=tmp_path / "state",
        accounts=[
            Account(id="claude-1", provider="claude", config_dir=tmp_path / "claude-1"),
            Account(id="codex-1", provider="codex", config_dir=tmp_path / "codex-1"),
        ],
        models=[
            Model(id="claude/sonnet", provider="claude", cli_model="sonnet"),
            Model(id="codex/gpt-6-astra", provider="codex", cli_model="gpt-6-astra"),
        ],
    )
    adapter = FakeAdapter()
    with TestClient(create_app(settings, TOKEN, adapter)) as client:
        # Default is text mode
        r1 = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json=payload(model="codex/gpt-6-astra"),
        )
        assert r1.status_code == 200
        assert r1.headers["X-LocalRouter-Mode"] == "text"

        # Explicit mode="exec"
        r2 = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json=payload(model="codex/gpt-6-astra", mode="exec"),
        )
        assert r2.status_code == 200
        assert r2.headers["X-LocalRouter-Mode"] == "exec"
        req = client.app.state.service.store.request(r2.headers["X-Request-ID"])
        assert json.loads(req["response"])["localrouter"]["mode"] == "exec"

        # Explicit exec=True
        r3 = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json=payload(model="codex/gpt-6-astra", exec=True),
        )
        assert r3.status_code == 200
        assert r3.headers["X-LocalRouter-Mode"] == "exec"

        # Explicit mode="text"
        r4 = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json=payload(model="codex/gpt-6-astra", mode="text"),
        )
        assert r4.status_code == 200
        assert r4.headers["X-LocalRouter-Mode"] == "text"

        # Mode="exec" on Claude fails with 400 unsupported_mode
        r5 = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json=payload(model="claude/sonnet", mode="exec"),
        )
        assert r5.status_code == 400
        assert r5.json()["error"]["metadata"]["error_type"] == "unsupported_mode"

        # Non-existent cwd fails with 400 invalid_cwd
        r6 = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json=payload(model="codex/gpt-6-astra", mode="exec", cwd="/nonexistent/dir/xyz"),
        )
        assert r6.status_code == 400
        assert r6.json()["error"]["metadata"]["error_type"] == "invalid_cwd"

        # Conflicting mode and exec fails validation
        r7 = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json=payload(model="codex/gpt-6-astra", mode="text", exec=True),
        )
        assert r7.status_code == 400
