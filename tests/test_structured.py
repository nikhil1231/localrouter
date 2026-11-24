import json
from pathlib import Path

import pytest
from conftest import HEADERS, payload

from localrouter import agy, claude, codex, structured
from localrouter.agy import AgyAdapter
from localrouter.claude import ClaudeAdapter
from localrouter.codex import CodexAdapter
from localrouter.config import Account, Model, Settings
from localrouter.errors import GatewayError

STRICT = {
    "type": "object",
    "properties": {"city": {"type": "string"}, "population": {"type": "integer"}},
    "required": ["city", "population"],
    "additionalProperties": False,
}
LOOSE = {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
FORMAT = {"type": "json_schema", "json_schema": {"name": "city", "schema": STRICT, "strict": True}}
MESSAGES = [{"role": "user", "content": "Largest city in Japan?"}]


def spec(schema=STRICT):
    return structured.parse_response_format(
        {"type": "json_schema", "json_schema": {"name": "city", "schema": schema}}
    )


# Request parsing and validation


def test_parse_response_format():
    assert structured.parse_response_format(None) is None
    assert structured.parse_response_format({"type": "text"}) is None
    assert structured.parse_response_format({"type": "json_object"}).schema == {"type": "object"}
    parsed = structured.parse_response_format(FORMAT)
    assert (parsed.kind, parsed.name, parsed.schema) == ("json_schema", "city", STRICT)
    for bad in (
        {"type": "xml"},
        {"type": "json_schema"},
        {"type": "json_schema", "json_schema": {"name": "x"}},
        {"type": "json_schema", "json_schema": {"schema": {"type": 5}}},
        {"type": "json_schema", "json_schema": {"schema": STRICT, "strict": "yes"}},
        {"type": "json_schema", "json_schema": {"schema": STRICT, "extra": 1}},
    ):
        with pytest.raises(ValueError):
            structured.parse_response_format(bad)


def test_openai_strict_subset():
    assert structured.openai_strict(STRICT)
    assert not structured.openai_strict(LOOSE)
    assert not structured.openai_strict({"type": "object"})
    assert not structured.openai_strict({"type": "array", "items": STRICT})
    nested = {
        **STRICT,
        "properties": {**STRICT["properties"], "tags": {"type": "array", "items": LOOSE}},
    }
    nested["required"] = [*STRICT["required"], "tags"]
    assert not structured.openai_strict(nested)


def test_check_accepts_fences_and_rejects_mismatches():
    assert structured.check('```json\n{"city": "Tokyo", "population": 1}\n```', spec()) == (
        '{"city": "Tokyo", "population": 1}'
    )
    with pytest.raises(structured.Invalid, match="not valid JSON"):
        structured.check("Tokyo", spec())
    with pytest.raises(structured.Invalid, match="population"):
        structured.check('{"city": "Tokyo", "population": "lots"}', spec())


# Through the API, with the fake adapter


def test_structured_answer_is_validated_and_returned(client, adapter):
    adapter.replies = ['{"city": "Tokyo", "population": 14000000}']
    response = client.post(
        "/v1/chat/completions", headers=HEADERS, json=payload(response_format=FORMAT)
    )
    assert response.status_code == 200
    content = response.json()["choices"][0]["message"]["content"]
    assert json.loads(content) == {"city": "Tokyo", "population": 14000000}
    assert adapter.outputs[0].schema == STRICT


def test_nonconforming_answer_is_corrected_once(client, adapter):
    adapter.replies = ["It is Tokyo.", '{"city": "Tokyo", "population": 1}']
    response = client.post(
        "/v1/chat/completions", headers=HEADERS, json=payload(response_format=FORMAT)
    )
    assert response.status_code == 200
    assert len(adapter.calls) == 2
    repair = adapter.calls[1][2]
    assert repair[-2] == {"role": "assistant", "content": "It is Tokyo."}
    assert "not valid JSON" in repair[-1]["content"]
    assert adapter.calls[1][3] is None  # replayed, not resumed
    assert response.json()["usage"]["completion_tokens"] == 4


def test_answer_that_never_conforms_is_an_error(client, adapter):
    adapter.replies = ["no", "still no"]
    response = client.post(
        "/v1/chat/completions", headers=HEADERS, json=payload(response_format=FORMAT)
    )
    assert response.status_code == 502
    assert response.json()["error"]["metadata"]["error_type"] == "invalid_structured_output"


def test_structured_stream_sends_only_the_validated_answer(client, adapter):
    adapter.replies = ["nope", '{"city": "Tokyo", "population": 1}']
    with client.stream(
        "POST",
        "/v1/chat/completions",
        headers=HEADERS,
        json=payload(response_format={"type": "json_object"}, stream=True),
    ) as response:
        chunks = [
            json.loads(line[6:]) for line in response.iter_lines() if line.startswith("data: {")
        ]
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert text == '{"city": "Tokyo", "population": 1}'


def test_bad_response_format_says_why(client, adapter):
    response = client.post(
        "/v1/chat/completions",
        headers=HEADERS,
        json=payload(response_format={"type": "json_schema", "json_schema": {"name": "x"}}),
    )
    assert response.status_code == 400
    assert "json_schema.schema" in response.json()["error"]["message"]
    assert not adapter.calls


def test_models_advertise_structured_output(client):
    model = client.get("/v1/models", headers=HEADERS).json()["data"][0]
    assert {"response_format", "structured_outputs"} <= set(model["supported_parameters"])


# Adapters


@pytest.fixture
def fake_auth(monkeypatch):
    async def authenticated(*args):
        return {"method": "ok"}

    monkeypatch.setattr("localrouter.auth.auth_status", authenticated)
    monkeypatch.setattr(codex, "auth_status", authenticated)
    monkeypatch.setattr(agy, "auth_status", lambda account: {"method": "oauth"})


def fake_cli(monkeypatch, module, *runs):
    seen = []
    runs = list(runs)

    async def source(argv, **kwargs):
        seen.append({"argv": argv, **kwargs})
        if "--system-prompt-file" in argv:
            # The file is deleted after the run, so read it while the "CLI" runs.
            seen[-1]["system"] = Path(argv[argv.index("--system-prompt-file") + 1]).read_text()
        for event in runs.pop(0):
            yield event

    monkeypatch.setattr(module, "json_lines", source)
    return seen


def make_settings(tmp_path):
    return Settings(
        state_dir=tmp_path / "state",
        accounts=[
            Account(id="a", config_dir=tmp_path / "a"),
            Account(id="c", provider="codex", config_dir=tmp_path / "c"),
            Account(id="g", provider="agy", config_dir=tmp_path / "g"),
        ],
        models=[
            Model(id="claude/m", provider="claude", cli_model="m"),
            Model(id="codex/m", provider="codex", cli_model="m"),
            Model(id="agy/m", provider="agy", cli_model="m"),
        ],
    )


async def collect(adapter, settings, index, output):
    return [
        e
        async for e in adapter.run(
            settings.accounts[index], settings.models[index], MESSAGES, None, output=output
        )
    ]


CODEX_DONE = {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}


def codex_answer(text):
    return {"type": "item.completed", "item": {"type": "agent_message", "text": text}}


async def test_claude_uses_native_schema(tmp_path, monkeypatch, fake_auth):
    settings = make_settings(tmp_path)
    seen = fake_cli(
        monkeypatch,
        claude,
        [
            {"type": "system", "subtype": "init", "session_id": "s", "tools": ["StructuredOutput"]},
            {
                "type": "stream_event",
                "event": {
                    "type": "content_block_delta",
                    "delta": {"type": "text_delta", "text": "Let me think. "},
                },
            },
            {
                "type": "result",
                "subtype": "success",
                "result": '{"city":"Tokyo","population":1}',
                "structured_output": {"city": "Tokyo", "population": 1},
                "session_id": "s",
                "usage": {},
            },
        ],
    )
    out = await collect(ClaudeAdapter(settings), settings, 0, spec())
    assert out[0] == {"type": "text", "text": '{"city": "Tokyo", "population": 1}'}
    argv = seen[0]["argv"]
    assert json.loads(argv[argv.index("--json-schema") + 1]) == STRICT


async def test_claude_still_rejects_other_tools(tmp_path, monkeypatch, fake_auth):
    settings = make_settings(tmp_path)
    fake_cli(
        monkeypatch,
        claude,
        [{"type": "system", "subtype": "init", "tools": ["StructuredOutput", "Bash"]}],
    )
    with pytest.raises(Exception) as error:
        await collect(ClaudeAdapter(settings), settings, 0, spec())
    assert error.value.code == "isolation_failed"
    fake_cli(
        monkeypatch, claude, [{"type": "system", "subtype": "init", "tools": ["StructuredOutput"]}]
    )
    with pytest.raises(Exception) as error:
        await collect(ClaudeAdapter(settings), settings, 0, None)
    assert error.value.code == "isolation_failed"


async def test_codex_native_schema_for_strict_subset(tmp_path, monkeypatch, fake_auth):
    settings = make_settings(tmp_path)
    seen = []

    async def source(argv, **kwargs):
        path = argv[argv.index("--output-schema") + 1]
        seen.append(json.loads(open(path).read()))
        for event in (codex_answer('{"city":"Tokyo","population":1}'), CODEX_DONE):
            yield event

    monkeypatch.setattr(codex, "json_lines", source)
    out = await collect(CodexAdapter(settings), settings, 1, spec())
    assert seen == [STRICT]
    assert out[0]["text"] == '{"city":"Tokyo","population":1}'
    assert not list((settings.state_dir / "work" / "c").glob("schema-*"))


async def test_codex_prompts_for_other_schemas(tmp_path, monkeypatch, fake_auth):
    settings = make_settings(tmp_path)
    seen = fake_cli(monkeypatch, codex, [codex_answer('{"city":"Tokyo"}'), CODEX_DONE])
    await collect(CodexAdapter(settings), settings, 1, spec(LOOSE))
    assert "--output-schema" not in seen[0]["argv"]
    assert "conforms to the JSON Schema" in seen[0]["stdin"]


async def test_codex_falls_back_when_openai_rejects_schema(tmp_path, monkeypatch, fake_auth):
    settings = make_settings(tmp_path)
    rejected = {
        "type": "turn.failed",
        "error": {"message": "Invalid schema for response_format 'codex_output_schema'"},
    }
    seen = fake_cli(monkeypatch, codex, [rejected], [codex_answer("{}"), CODEX_DONE])
    out = await collect(CodexAdapter(settings), settings, 1, spec())
    assert "--output-schema" in seen[0]["argv"] and "--output-schema" not in seen[1]["argv"]
    assert out[0]["text"] == "{}"


async def test_agy_prompts_for_schema(tmp_path, monkeypatch, fake_auth):
    settings = make_settings(tmp_path)
    seen = fake_cli(
        monkeypatch,
        agy,
        [{"event": "result", "result": {"status": "SUCCESS", "response": "{}"}}],
    )
    await collect(AgyAdapter(settings), settings, 2, spec())
    prompt = next(a for a in seen[0]["argv"] if a.startswith("--prompt="))
    assert '"population"' in prompt
    assert "--json-schema" not in seen[0]["argv"]


async def test_claude_prompts_for_json_object(tmp_path, monkeypatch, fake_auth):
    settings = make_settings(tmp_path)
    seen = fake_cli(
        monkeypatch,
        claude,
        [
            {"type": "system", "subtype": "init", "session_id": "s", "tools": []},
            {"type": "result", "subtype": "success", "result": '{"a": 1}', "session_id": "s"},
        ],
    )
    out = await collect(
        ClaudeAdapter(settings),
        settings,
        0,
        structured.parse_response_format({"type": "json_object"}),
    )
    argv = seen[0]["argv"]
    assert "--json-schema" not in argv
    assert "single JSON object" in seen[0]["system"]
    assert out[0]["text"] == '{"a": 1}'


async def test_claude_system_prompt_goes_in_a_file_that_is_removed(
    tmp_path, monkeypatch, fake_auth
):
    settings = make_settings(tmp_path)
    seen = fake_cli(
        monkeypatch,
        claude,
        [
            {"type": "system", "subtype": "init", "session_id": "s", "tools": []},
            {"type": "result", "subtype": "success", "result": "ok", "session_id": "s"},
        ],
    )
    big = "x" * 200_000  # over Linux's 128 KiB per-argument cap
    messages = [{"role": "system", "content": big}, *MESSAGES]
    async for _ in ClaudeAdapter(settings).run(
        settings.accounts[0], settings.models[0], messages, None
    ):
        pass
    argv = seen[0]["argv"]
    assert "--system-prompt" not in argv
    assert seen[0]["system"] == big
    assert max(len(a) for a in argv) < 10_000
    assert not Path(argv[argv.index("--system-prompt-file") + 1]).exists()


async def test_claude_rejects_oversized_schema(tmp_path, monkeypatch, fake_auth):
    settings = make_settings(tmp_path)
    fake_cli(monkeypatch, claude)
    schema = {"type": "object", "description": "x" * 150_000}
    with pytest.raises(GatewayError) as caught:
        await collect(
            ClaudeAdapter(settings),
            settings,
            0,
            structured.parse_response_format(
                {"type": "json_schema", "json_schema": {"name": "s", "schema": schema}}
            ),
        )
    assert caught.value.code == "schema_too_large"
    assert caught.value.status == 413
    assert caught.value.cooldown == 0
    assert not list((settings.state_dir / "work" / "a").glob("system-*"))
