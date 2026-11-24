"""Reasoning effort and web search: request parsing, routing and the CLI flags they become."""

import pytest
from conftest import HEADERS, TOKEN, payload
from fastapi.testclient import TestClient
from test_providers import codex_ok, make_settings, run  # noqa: F401 (fixture)

from localrouter import claude, codex
from localrouter.app import create_app
from localrouter.claude import ClaudeAdapter
from localrouter.codex import CodexAdapter
from localrouter.errors import GatewayError

URL = "/api/v1/chat/completions"


@pytest.fixture
def fake_auth(monkeypatch):
    async def authenticated(*args):
        return {"authMethod": "claude.ai"}

    monkeypatch.setattr("localrouter.auth.auth_status", authenticated)


class Recorder:
    """Fake adapter that keeps the options each run was given."""

    def __init__(self):
        self.options = []
        self.models = []

    async def run(self, account, model, messages, session, output=None, **kwargs):
        self.options.append(kwargs)
        self.models.append(model.id)
        yield {"type": "text", "text": "ok"}
        yield {"type": "result", "session": "s", "usage": {}}


@pytest.fixture
def recorder():
    return Recorder()


@pytest.fixture
def api(settings, recorder):
    with TestClient(create_app(settings, TOKEN, recorder)) as client:
        yield client


@pytest.mark.parametrize(
    "body,effort",
    [
        ({"reasoning": {"effort": "high"}}, "high"),
        ({"reasoning_effort": "medium"}, "medium"),
        ({"reasoning": {"effort": "max"}, "reasoning_effort": "max"}, "max"),
        ({"reasoning_effort": "minimal"}, "low"),  # the CLIs' floor
        ({"reasoning_effort": "none"}, "low"),
        ({}, None),
    ],
)
def test_effort_reaches_the_adapter(api, recorder, body, effort):
    response = api.post(URL, headers=HEADERS, json=payload(**body))
    assert response.status_code == 200
    assert recorder.options[0]["effort"] == effort
    assert "x-localrouter-ignored-parameters" not in response.headers


def test_effort_is_honoured_under_require_parameters(api, recorder):
    body = payload(reasoning={"effort": "high"}, provider={"require_parameters": True})
    assert api.post(URL, headers=HEADERS, json=body).status_code == 200


@pytest.mark.parametrize(
    "body",
    [
        {"reasoning_effort": "extreme"},
        {"reasoning": {"effort": "high"}, "reasoning_effort": "low"},
        {"plugins": [{"id": "file-parser"}]},
        {"plugins": [{"id": "web"}], "mode": "exec"},
        {"model": "claude/test:online", "exec": True},
    ],
)
def test_invalid_effort_and_web_requests_fail(api, recorder, body):
    response = api.post(URL, headers=HEADERS, json=payload(**body))
    assert response.status_code == 400
    assert recorder.options == []


def test_reasoning_token_budget_is_disclosed_as_ignored(api, recorder):
    response = api.post(
        URL, headers=HEADERS, json=payload(reasoning={"effort": "low", "max_tokens": 2000})
    )
    assert response.headers["x-localrouter-ignored-parameters"] == "reasoning"
    assert recorder.options[0]["effort"] == "low"


@pytest.mark.parametrize(
    "body",
    [
        {"plugins": [{"id": "web", "max_results": 3}]},
        {"model": "claude/test:online"},
    ],
)
def test_web_search_reaches_the_adapter(api, recorder, body):
    response = api.post(URL, headers=HEADERS, json=payload(**body))
    assert response.status_code == 200
    assert recorder.options[0]["web"] is True
    assert recorder.models == ["claude/test"]
    assert response.json()["model"] == "claude/test"


def test_disabled_web_plugin_is_off(api, recorder):
    body = payload(plugins=[{"id": "web", "enabled": False}])
    assert api.post(URL, headers=HEADERS, json=body).status_code == 200
    assert recorder.options[0]["web"] is False


def test_agy_rejects_web_and_discloses_effort(tmp_path, recorder):
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings, TOKEN, recorder)) as client:
        web = client.post(URL, headers=HEADERS, json=payload(model="agy/m:online"))
        assert web.status_code == 400
        effort = client.post(
            URL, headers=HEADERS, json=payload(model="agy/m", reasoning_effort="high")
        )
        assert effort.status_code == 200
        assert effort.headers["x-localrouter-ignored-parameters"] == "reasoning_effort"
        strict = client.post(
            URL,
            headers=HEADERS,
            json=payload(
                model="agy/m", reasoning_effort="high", provider={"require_parameters": True}
            ),
        )
        assert strict.status_code == 400
        models = {m["id"]: m for m in client.get("/api/v1/models", headers=HEADERS).json()["data"]}
    assert "reasoning" in models["codex/m"]["supported_parameters"]
    assert "reasoning" not in models["agy/m"]["supported_parameters"]


# --- Claude CLI ---


def claude_init(tools):
    return {
        "type": "system",
        "subtype": "init",
        "session_id": "s",
        "tools": tools,
        "apiKeySource": "none",
    }


def text_delta(text):
    return {
        "type": "stream_event",
        "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}},
    }


def message(kind):
    return (
        {"type": "stream_event", "event": {"type": "message_start"}}
        if kind == "start"
        else {
            "type": "stream_event",
            "event": {"type": "message_delta", "delta": {"stop_reason": kind}},
        }
    )


async def claude_run(settings, monkeypatch, events, **kwargs):
    seen = {}

    async def source(argv, **inner):
        seen["argv"] = argv
        for event in events:
            yield event

    monkeypatch.setattr(claude, "json_lines", source)
    out = [
        e
        async for e in ClaudeAdapter(settings).run(
            settings.accounts[0],
            settings.models[0],
            [{"role": "user", "content": "hi"}],
            None,
            **kwargs,
        )
    ]
    return out, seen["argv"]


async def test_claude_web_search_streams_only_the_answer(settings, monkeypatch, fake_auth):
    events = [
        claude_init(["WebSearch"]),
        message("start"),
        text_delta("Let me look that up."),
        message("tool_use"),
        message("start"),
        text_delta("It is "),
        text_delta("3.15.2."),
        message("end_turn"),
        {"type": "result", "subtype": "success", "result": "It is 3.15.2.", "usage": {}},
    ]
    out, argv = await claude_run(settings, monkeypatch, events, web=True, effort="high")
    assert [e["text"] for e in out if e["type"] == "text"] == ["It is 3.15.2."]
    assert argv[argv.index("--tools") + 1] == "WebSearch"
    assert argv[argv.index("--allowedTools") + 1] == "WebSearch"
    assert argv[argv.index("--effort") + 1] == "high"
    assert "WebFetch" not in " ".join(argv)


async def test_claude_without_web_keeps_tools_off(settings, monkeypatch, fake_auth):
    events = [
        claude_init([]),
        text_delta("Hi"),
        {"type": "result", "subtype": "success", "result": "Hi", "usage": {}},
    ]
    out, argv = await claude_run(settings, monkeypatch, events)
    assert out[0] == {"type": "text", "text": "Hi"}
    assert argv[argv.index("--tools") + 1] == ""
    assert "--allowedTools" not in argv and "--effort" not in argv


@pytest.mark.parametrize("web,tools", [(True, ["WebSearch", "WebFetch"]), (False, ["WebSearch"])])
async def test_claude_unexpected_tools_fail_isolation(settings, monkeypatch, fake_auth, web, tools):
    with pytest.raises(GatewayError) as exc:
        await claude_run(settings, monkeypatch, [claude_init(tools)], web=web)
    assert exc.value.code == "isolation_failed"


# --- Codex CLI ---

DONE = [
    {"type": "item.completed", "item": {"type": "agent_message", "text": "Checking."}},
    {"type": "item.completed", "item": {"type": "web_search", "query": "q"}},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "answer"}},
    {"type": "turn.completed", "usage": {}},
]


async def test_codex_web_search_and_effort_flags(tmp_path, monkeypatch, codex_ok):  # noqa: F811
    settings = make_settings(tmp_path)
    out, seen = await run(
        CodexAdapter(settings),
        settings,
        settings.accounts[0],
        settings.models[0],
        monkeypatch,
        codex,
        DONE,
        web=True,
        effort="xhigh",
    )
    assert out[0] == {"type": "text", "text": "answer"}
    argv = seen["argv"]
    assert "web_search=live" in argv and "web_search=disabled" not in argv
    assert "model_reasoning_effort=xhigh" in argv
    assert "shell_tool" in argv and argv[argv.index("--sandbox") + 1] == "read-only"


async def test_codex_defaults_keep_search_off(tmp_path, monkeypatch, codex_ok):  # noqa: F811
    settings = make_settings(tmp_path)
    _, seen = await run(
        CodexAdapter(settings),
        settings,
        settings.accounts[0],
        settings.models[0],
        monkeypatch,
        codex,
        DONE,
    )
    assert "web_search=disabled" in seen["argv"]
    assert not any("model_reasoning_effort" in a for a in seen["argv"])


async def test_codex_unsupported_effort_is_a_client_error(
    tmp_path,
    monkeypatch,
    codex_ok,  # noqa: F811
):
    settings = make_settings(tmp_path)
    events = [
        {
            "type": "turn.failed",
            "error": {
                "message": "Unsupported value: 'minimal' is not supported with the 'm' model. "
                "param: reasoning.effort"
            },
        }
    ]
    with pytest.raises(GatewayError) as exc:
        await run(
            CodexAdapter(settings),
            settings,
            settings.accounts[0],
            settings.models[0],
            monkeypatch,
            codex,
            events,
            effort="minimal",
        )
    assert exc.value.code == "effort_unsupported" and exc.value.status == 400
