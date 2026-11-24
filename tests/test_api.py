import json
import time

import pytest
from conftest import HEADERS, payload

from localrouter.errors import GatewayError


def test_auth_and_model_list(client):
    assert client.get("/healthz").status_code == 200
    assert client.get("/v1/models").status_code == 401
    result = client.get("/v1/models", headers=HEADERS).json()
    assert [m["id"] for m in result["data"]] == ["claude/test"]


@pytest.mark.parametrize(
    "extra", [{"temperature": 3}, {"tools": [{"type": "function"}]}, {"unknown": 100}]
)
def test_unsupported_parameters_fail(client, extra, adapter):
    response = client.post("/v1/chat/completions", headers=HEADERS, json=payload(**extra))
    assert response.status_code == 400
    assert not adapter.calls


def test_invalid_order(client):
    result = client.post(
        "/v1/chat/completions",
        headers=HEADERS,
        json=payload(messages=[{"role": "assistant", "content": "secret input"}]),
    )
    assert result.status_code == 400
    assert "secret input" not in result.text


def test_nonstream_and_explicit_resume(client, adapter):
    body = payload()
    response = client.post("/v1/chat/completions", headers=HEADERS, json=body)
    assert response.status_code == 200
    result = response.json()
    assert result["choices"][0]["message"]["content"] == "Hello world"
    assert result["usage"]["prompt_tokens"] == 130
    cid = response.headers["x-conversation-id"]
    body["messages"] += [result["choices"][0]["message"], {"role": "user", "content": "Next"}]
    followup = client.post(
        "/v1/chat/completions", headers={**HEADERS, "X-Conversation-ID": cid}, json=body
    )
    assert followup.status_code == 200
    assert adapter.calls[1][0] == adapter.calls[0][0]
    assert adapter.calls[1][3] == "session-1"
    assert followup.headers["x-routing-reason"] == "conversation_affinity"


def test_history_conflict_and_unknown_conversation(client, adapter):
    first = client.post("/v1/chat/completions", headers=HEADERS, json=payload())
    cid = first.headers["x-conversation-id"]
    result = client.post(
        "/v1/chat/completions", headers={**HEADERS, "X-Conversation-ID": cid}, json=payload()
    )
    assert result.status_code == 409
    assert len(adapter.calls) == 1
    assert (
        client.post(
            "/v1/chat/completions",
            headers={**HEADERS, "X-Conversation-ID": "missing"},
            json=payload(),
        ).status_code
        == 404
    )


def test_idempotency_replays_without_execution(client, adapter):
    headers = {**HEADERS, "Idempotency-Key": "one-turn"}
    first = client.post("/v1/chat/completions", headers=headers, json=payload())
    second = client.post("/v1/chat/completions", headers=headers, json=payload())
    assert first.json() == second.json()
    assert first.headers["x-conversation-id"] == second.headers["x-conversation-id"]
    assert len(adapter.calls) == 1
    mismatch = client.post(
        "/v1/chat/completions",
        headers=headers,
        json=payload(messages=[{"role": "user", "content": "Different"}]),
    )
    assert mismatch.status_code == 409


def test_stream_format_and_usage(client):
    result = client.post(
        "/v1/chat/completions",
        headers=HEADERS,
        json=payload(stream=True, stream_options={"include_usage": True}),
    )
    assert result.status_code == 200
    lines = [line[6:] for line in result.text.splitlines() if line.startswith("data: ")]
    assert lines[-1] == "[DONE]"
    chunks = [json.loads(line) for line in lines[:-1]]
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    assert (
        "".join(c["choices"][0]["delta"].get("content", "") for c in chunks if c["choices"])
        == "Hello world"
    )
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"
    assert chunks[-1]["usage"]["total_tokens"] == 132


def test_provider_never_falls_back(client, adapter):
    response = client.post(
        "/v1/chat/completions", headers=HEADERS, json=payload(model="codex/test")
    )
    assert response.status_code == 503
    assert response.json()["error"]["metadata"]["error_type"] == "provider_unavailable"
    assert not adapter.calls


def test_same_provider_pre_output_failover(client, adapter):
    adapter.failures["a"] = GatewayError("rate_limit", "exhausted", 503)
    result = client.post("/v1/chat/completions", headers=HEADERS, json=payload())
    assert result.status_code == 200
    assert [c[0] for c in adapter.calls] == ["a", "b"]
    assert result.headers["x-account-id"] == "b"


def test_unavailable_error_says_why_each_account_is_out(client, adapter):
    adapter.failures["a"] = GatewayError(
        "rate_limit", "Claude reported rate_limit: 429 slow down", 503
    )
    client.put(
        "/admin/accounts/b/quota",
        headers=HEADERS,
        json={"window": "seven_day", "used_percentage": 100, "resets_at": time.time() + 7200},
    )
    first = client.post("/v1/chat/completions", headers=HEADERS, json=payload())
    assert first.status_code == 503
    assert (
        "a: failed on this request (rate_limit: Claude reported rate_limit: 429 slow down)"
        in (first.json()["error"]["message"])
    )
    # The next request is refused while a cools down, and is told when to come back.
    second = client.post("/v1/chat/completions", headers=HEADERS, json=payload())
    error = second.json()["error"]
    assert second.status_code == 503
    assert (
        "a: cooling down for 60s after rate_limit: Claude reported rate_limit" in error["message"]
    )
    assert "b: seven_day quota at 100% until" in error["message"]
    assert 55 <= int(second.headers["retry-after"]) <= 60
    assert error["metadata"]["retry_after"] == int(second.headers["retry-after"])


def test_quota_observations_and_unknown_fallback(client, adapter):
    now = time.time()
    for account, short, weekly in [("a", 20, 85), ("b", 50, 40)]:
        for window, value in [("five_hour", short), ("seven_day", weekly)]:
            result = client.put(
                f"/admin/accounts/{account}/quota",
                headers=HEADERS,
                json={"window": window, "used_percentage": value, "resets_at": now + 3600},
            )
            assert result.status_code == 200
    result = client.post("/v1/chat/completions", headers=HEADERS, json=payload())
    assert result.headers["x-account-id"] == "b"
    assert result.headers["x-routing-reason"] == "lowest_observed_usage"


def test_unknown_usage_rotates_new_chats(client, adapter):
    for _ in range(3):
        assert (
            client.post("/v1/chat/completions", headers=HEADERS, json=payload()).status_code == 200
        )
    assert [call[0] for call in adapter.calls] == ["a", "b", "a"]


def test_exhausted_accounts_do_not_use_other_provider(client):
    for account in ("a", "b"):
        client.put(
            f"/admin/accounts/{account}/quota",
            headers=HEADERS,
            json={"window": "five_hour", "used_percentage": 100, "resets_at": time.time() + 3600},
        )
    response = client.post("/v1/chat/completions", headers=HEADERS, json=payload())
    assert response.status_code == 503


def test_usage_is_recorded_per_project(client):
    client.post("/v1/chat/completions", headers={**HEADERS, "X-Title": "my app!"}, json=payload())
    client.post("/v1/chat/completions", headers={**HEADERS, "X-Title": "my app!"}, json=payload())
    client.post(
        "/v1/chat/completions",
        headers={**HEADERS, "X-LocalRouter-Project": "other", "X-Title": "ignored"},
        json=payload(),
    )
    rows = client.get("/admin/usage", headers=HEADERS).json()["rows"]
    by_project = {r["project"]: r for r in rows}
    assert set(by_project) == {"my-app", "other"}
    mine = by_project["my-app"]
    assert mine["requests"] == 2 and mine["errors"] == 0
    assert (mine["input"], mine["cache_read"], mine["cache_write"], mine["output"]) == (
        20,
        200,
        40,
        4,
    )
    assert mine["total_tokens"] == 264
    detailed = client.get(
        "/admin/usage?by=project,model,account&granularity=day", headers=HEADERS
    ).json()["rows"]
    assert all(r["model"] == "claude/test" and "period" in r for r in detailed)
    text = client.get("/admin/usage?format=table&granularity=hour", headers=HEADERS).text
    assert "my-app" in text and "cache_read" in text
    assert client.get("/admin/usage?by=prompt", headers=HEADERS).status_code == 400


def test_usage_counts_errors_and_unlabelled_callers(client, adapter):
    adapter.failures = {"a": GatewayError("bad", "nope"), "b": GatewayError("bad", "nope")}
    client.post("/v1/chat/completions", headers=HEADERS, json=payload())
    rows = client.get("/admin/usage", headers=HEADERS).json()["rows"]
    # TestClient's peer is "testclient", which is not an IP address.
    assert [(r["project"], r["requests"], r["errors"]) for r in rows] == [("testclient", 1, 1)]
