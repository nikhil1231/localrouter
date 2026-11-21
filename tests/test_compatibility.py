import json

import pytest
from conftest import HEADERS, FakeAdapter, payload
from fastapi.testclient import TestClient

from localrouter.app import create_app
from localrouter.config import Model
from localrouter.errors import GatewayError
from localrouter.listeners import validate_bind


def test_openrouter_chat_envelope(client):
    response = client.post("/api/v1/chat/completions", headers=HEADERS, json=payload())
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"id", "object", "created", "model", "provider", "choices", "usage"}
    assert body["provider"] == "Anthropic"
    assert body["choices"][0]["native_finish_reason"] == "end_turn"
    assert body["choices"][0]["message"]["role"] == "assistant"
    assert body["usage"]["prompt_tokens_details"]["cached_tokens"] == 100
    assert client.get("/api/v1/models", headers=HEADERS).status_code == 200


def test_openrouter_stream_always_includes_usage(client):
    response = client.post(
        "/api/v1/chat/completions",
        headers=HEADERS,
        json=payload(stream=True, stream_options={"include_usage": False}),
    )
    lines = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    assert lines.pop() == "[DONE]"
    chunks = [json.loads(line) for line in lines]
    assert len({chunk["created"] for chunk in chunks}) == 1
    assert len({chunk["id"] for chunk in chunks}) == 1
    assert all(chunk["provider"] == "Anthropic" for chunk in chunks)
    assert all(chunk["choices"] for chunk in chunks)
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["choices"][0]["native_finish_reason"] == "end_turn"
    assert chunks[-1]["usage"]["total_tokens"] == 132


def test_numeric_error_envelope(client):
    response = client.post(
        "/api/v1/chat/completions", headers=HEADERS, json=payload(model="missing")
    )
    assert response.status_code == 400
    assert response.json()["error"] == {
        "code": 400,
        "message": "Unknown model alias",
        "metadata": {"error_type": "unknown_model"},
    }
    missing = client.get("/api/v1/responses", headers=HEADERS)
    assert missing.json()["error"]["code"] == 404


def test_midstream_error_has_completion_choice(settings):
    class Broken:
        async def run(self, *args, **kwargs):
            yield {"type": "text", "text": "some text"}
            raise GatewayError("rate_limit", "rate limit", 429)

    with TestClient(create_app(settings, "x" * 32, Broken())) as client:
        response = client.post(
            "/api/v1/chat/completions",
            headers={"Authorization": "Bearer " + "x" * 32},
            json=payload(stream=True),
        )
    events = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")
    ]
    error = events[-1]
    assert error["object"] == "chat.completion.chunk"
    assert error["choices"][0]["finish_reason"] == "error"
    assert error["error"]["code"] == 429


def test_generation_parameters_follow_openrouter_policy(client, adapter):
    response = client.post(
        "/api/v1/chat/completions",
        headers=HEADERS,
        json=payload(temperature=0.7, max_tokens=100, top_p=0.9),
    )
    assert response.status_code == 200
    assert set(response.headers["x-localrouter-ignored-parameters"].split(",")) == {
        "temperature",
        "max_tokens",
        "top_p",
    }
    response = client.post(
        "/api/v1/chat/completions",
        headers=HEADERS,
        json=payload(temperature=0.7, provider={"require_parameters": True}),
    )
    assert response.status_code == 400
    assert len(adapter.calls) == 1


def test_text_parts_developer_and_consecutive_user_messages(client, adapter):
    messages = [
        {"role": "developer", "content": "Be concise"},
        {
            "role": "user",
            "name": "alice",
            "content": [{"type": "text", "text": "Hello", "cache_control": {"type": "ephemeral"}}],
        },
        {"role": "user", "content": [{"type": "text", "text": " world"}]},
    ]
    response = client.post(
        "/api/v1/chat/completions",
        headers=HEADERS,
        json=payload(messages=messages, user="example", metadata={"purpose": "test"}),
    )
    assert response.status_code == 200
    assert "cache_control" in response.headers["x-localrouter-ignored-parameters"]
    assert adapter.calls[0][2][1] == {"role": "user", "name": "alice", "content": "Hello"}


def test_standard_session_id_resumes_without_custom_headers(client, adapter):
    body = payload(session_id="my-session")
    first = client.post("/api/v1/chat/completions", headers=HEADERS, json=body)
    body["messages"] += [first.json()["choices"][0]["message"], {"role": "user", "content": "next"}]
    second = client.post("/api/v1/chat/completions", headers=HEADERS, json=body)
    assert second.status_code == 200
    assert adapter.calls[-1][3] == "session-1"
    assert first.headers["x-conversation-id"] == second.headers["x-conversation-id"]


def test_prompt_and_default_model(client):
    response = client.post("/api/v1/chat/completions", headers=HEADERS, json={"prompt": "hello"})
    assert response.status_code == 200
    assert response.json()["model"] == "claude/test"


def test_fallback_preference_is_honoured(client, adapter):
    adapter.failures["a"] = GatewayError("rate_limit", "exhausted", 429)
    response = client.post(
        "/api/v1/chat/completions",
        headers=HEADERS,
        json=payload(provider={"allow_fallbacks": False}),
    )
    assert response.status_code == 429
    assert len(adapter.calls) == 1


@pytest.mark.parametrize(
    "address,expected",
    [
        ("127.0.0.1", 200),
        ("::1", 200),
        ("172.17.0.2", 200),
        ("192.168.0.50", 403),
        ("8.8.8.8", 403),
    ],
)
def test_token_free_mode_checks_real_peer(settings, address, expected):
    settings.auth_mode = "local"
    settings.trusted_networks = ["172.17.0.0/16"]
    with TestClient(create_app(settings, adapter=FakeAdapter()), client=(address, 1234)) as client:
        # A spoofed forwarded header cannot authorize a remote peer.
        response = client.get("/api/v1/models", headers={"X-Forwarded-For": "127.0.0.1"})
        assert response.status_code == expected
        if expected == 200:
            assert (
                client.get("/api/v1/models", headers={"Authorization": "Bearer unused"}).status_code
                == 200
            )


@pytest.mark.parametrize(
    "headers",
    [{"Origin": "https://example.com"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}],
)
def test_token_free_mode_rejects_browser_requests(settings, headers):
    settings.auth_mode = "local"
    with TestClient(
        create_app(settings, adapter=FakeAdapter()), client=("127.0.0.1", 1234)
    ) as client:
        response = client.post("/api/v1/chat/completions", headers=headers, json=payload())
        assert response.status_code == 403


def test_authless_generation_and_exact_model_id(settings):
    settings.auth_mode = "local"
    settings.models = [
        Model(id="anthropic/claude-sonnet-5.5", provider="claude", cli_model="claude-sonnet-5-5")
    ]
    with TestClient(
        create_app(settings, adapter=FakeAdapter()), client=("127.0.0.1", 1234)
    ) as client:
        result = client.post(
            "/api/v1/chat/completions", json=payload(model="anthropic/claude-sonnet-5.5")
        )
        assert result.status_code == 200
        assert result.json()["model"] == "anthropic/claude-sonnet-5.5"


def test_local_mode_cannot_bind_lan_or_wildcard(settings):
    settings.auth_mode = "local"
    settings.trusted_networks = ["172.17.0.0/16"]
    for address in ("0.0.0.0", "::", "192.168.0.219"):
        with pytest.raises(ValueError):
            validate_bind(address, settings)
    assert str(validate_bind("172.17.0.1", settings)) == "172.17.0.1"
