import asyncio
import os
import time
import uuid
from types import SimpleNamespace

import pytest
from conftest import HEADERS, TOKEN, FakeAdapter, payload
from fastapi.testclient import TestClient

from localrouter.app import create_app
from localrouter.config import RoutingPolicy
from localrouter.dashboard import StatsSource, create_dashboard_app
from localrouter.errors import GatewayError
from localrouter.schemas import ChatRequest
from localrouter.service import Service
from localrouter.store import Store


def observe(store, account, short, weekly, reset=None):
    for window, value in (("five_hour", short), ("seven_day", weekly)):
        store.observe(account, window, value, reset or time.time() + 600, "test")


def post(client, **kwargs):
    return client.post("/v1/chat/completions", headers=HEADERS, json=payload(**kwargs))


@pytest.mark.parametrize("window", ["five_hour", "seven_day"])
@pytest.mark.parametrize(
    "used,normal,priority", [(89.9, 200, 200), (90, 503, 200), (100, 503, 503)]
)
def test_reserve_boundaries(client, window, used, normal, priority):
    store = client.app.state.service.store
    for account in ("a", "b"):
        store.observe(account, window, used, time.time() + 600, "test")
    result = post(client)
    assert result.status_code == normal
    if used == 90:
        assert result.json()["error"]["metadata"]["error_type"] == "quota_reserved"
        assert 590 <= int(result.headers["retry-after"]) <= 600
    assert post(client, priority=True).status_code == priority


def test_priority_prefers_shared_allowance_over_affinity(client):
    service = client.app.state.service
    observe(service.store, "a", 95, 20)
    observe(service.store, "b", 50, 60)
    account, reason = service.router.select(service.settings.models[0], pinned="a", priority=True)
    assert account.id == "b"
    observe(service.store, "b", 95, 60)
    account, reason = service.router.select(service.settings.models[0], pinned="a", priority=True)
    assert account.id == "a"
    assert reason == "conversation_affinity_priority_reserve"


def test_stale_reserve_is_protected_until_reset_or_new_observation(client):
    service = client.app.state.service
    observe(service.store, "a", 90, 10)
    observe(service.store, "b", 10, 90)
    service.store.db.execute("UPDATE quota SET observed=0")
    assert post(client).status_code == 503
    assert post(client, priority=True).status_code == 200
    observe(service.store, "a", 20, 10)
    assert post(client).headers["x-account-id"] == "a"
    service.store.db.execute("UPDATE quota SET resets=?", (time.time() - 1,))
    assert post(client).status_code == 200


@pytest.mark.parametrize(
    "mode,weight,expected",
    [
        ("five_hour", 0.5, "b"),
        ("weekly", 0.5, "a"),
        ("custom", 0.75, "b"),
        ("custom", 0.25, "a"),
        ("balanced", 0.5, "a"),
        ("least_recently_used", 0.5, "a"),
    ],
)
def test_routing_modes_and_preview_agree(client, mode, weight, expected):
    service = client.app.state.service
    observe(service.store, "a", 85, 20)
    observe(service.store, "b", 20, 85)
    policy = RoutingPolicy(mode=mode, five_hour_weight=weight)
    result = client.post(
        "/admin/routing/preview", headers=HEADERS, json={"policy": policy.model_dump()}
    )
    assert result.json()["normal"]["account"] == expected
    # Preview neither saves the draft nor updates last-used state.
    assert service.router.policy.mode == "balanced"
    assert service.store.account_state("a")["last_used"] == 0
    assert (
        client.put("/admin/routing", headers=HEADERS, json=policy.model_dump()).status_code == 200
    )
    assert post(client).headers["x-account-id"] == expected


def test_strict_unknown_quota_allows_priority_and_releases_normal_when_fresh(client):
    policy = RoutingPolicy(unknown_quota="block_normal")
    client.put("/admin/routing", headers=HEADERS, json=policy.model_dump())
    result = post(client)
    assert result.status_code == 503
    assert result.json()["error"]["metadata"]["error_type"] == "quota_unknown"
    assert post(client, priority=True).status_code == 200
    store = client.app.state.service.store
    store.observe("a", "five_hour", 20, time.time() + 600, "test")
    assert post(client).status_code == 503
    store.observe("a", "seven_day", 20, time.time() + 600, "test")
    assert post(client).headers["x-account-id"] == "a"


def test_per_window_reserves_and_disable(client):
    store = client.app.state.service.store
    observe(store, "a", 85, 30)
    observe(store, "b", 30, 96)
    policy = RoutingPolicy(five_hour_reserve=20, seven_day_reserve=5)
    client.put("/admin/routing", headers=HEADERS, json=policy.model_dump())
    assert post(client).status_code == 503
    client.put(
        "/admin/routing",
        headers=HEADERS,
        json=policy.model_copy(update={"reserve_enabled": False}).model_dump(),
    )
    assert post(client).status_code == 200
    observe(store, "a", 100, 30)
    observe(store, "b", 30, 100)
    assert post(client, priority=True).status_code == 503


def test_policy_persists_across_restart(settings, adapter):
    with TestClient(create_app(settings, TOKEN, adapter)) as client:
        result = client.get("/admin/routing", headers=HEADERS).json()
        assert result["defaults"]["five_hour_reserve"] == 10
        policy = RoutingPolicy(mode="weekly", five_hour_reserve=15)
        client.put("/admin/routing", headers=HEADERS, json=policy.model_dump())
    with TestClient(create_app(settings, TOKEN, adapter)) as client:
        assert client.get("/admin/routing", headers=HEADERS).json()["policy"] == policy.model_dump()


def test_routing_validation_and_access(client):
    assert client.get("/admin/routing").status_code == 401
    assert client.put("/admin/routing", json={}).status_code == 401
    assert client.post("/admin/routing/preview", json={}).status_code == 401
    for body in (
        {"five_hour_reserve": -1},
        {"seven_day_reserve": 101},
        {"mode": "random"},
        {"five_hour_weight": 2},
        {"other": True},
    ):
        assert client.put("/admin/routing", headers=HEADERS, json=body).status_code == 400
    assert (
        client.post(
            "/admin/routing/preview", headers=HEADERS, json={"provider": "other"}
        ).status_code
        == 400
    )
    for priority in ("true", 1, None):
        assert post(client, priority=priority).status_code == 400


def test_existing_chat_moves_out_of_reserve_and_priority_is_per_request(client, adapter):
    first = post(client)
    cid = first.headers["x-conversation-id"]
    store = client.app.state.service.store
    observe(store, "a", 95, 20)
    observe(store, "b", 40, 20)
    messages = payload()["messages"] + [
        first.json()["choices"][0]["message"],
        {"role": "user", "content": "Next"},
    ]
    result = client.post(
        "/v1/chat/completions",
        headers={**HEADERS, "X-Conversation-ID": cid},
        json=payload(messages=messages),
    )
    assert result.status_code == 200
    assert result.headers["x-account-id"] == "b"
    assert adapter.calls[-1][3] is None
    observe(store, "b", 95, 20)
    assert post(client, priority=True).status_code == 200
    assert post(client).status_code == 503


def test_priority_not_part_of_idempotent_generation(client, adapter):
    headers = {**HEADERS, "Idempotency-Key": "same-generation"}
    first = client.post("/v1/chat/completions", headers=headers, json=payload(priority=True))
    observe(client.app.state.service.store, "a", 100, 100)
    observe(client.app.state.service.store, "b", 100, 100)
    replay = client.post("/v1/chat/completions", headers=headers, json=payload())
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert len(adapter.calls) == 1


async def test_queued_request_uses_latest_quota_and_policy(settings):
    store = Store(os.environ["DATABASE_URL"])
    adapter = FakeAdapter()
    adapter.delay = 0.1
    service = Service(settings, store, adapter)
    try:
        first = await service.start(ChatRequest(**payload()))
        waiting = asyncio.create_task(service.start(ChatRequest(**payload())))
        await asyncio.sleep(0.01)
        for account in ("a", "b"):
            observe(store, account, 85, 10)
        store.save_routing_policy(RoutingPolicy(five_hour_reserve=20))
        while (await first.next())["type"] != "done":
            pass
        second = await waiting
        with pytest.raises(GatewayError) as error:
            await second.next()
        assert error.value.code == "quota_reserved"
        assert len(adapter.calls) == 1
    finally:
        await service.close()
        store.close()


def test_cli_priority_uses_same_reserve_and_explicit_account_cannot_bypass(client):
    store = client.app.state.service.store
    for account in ("a", "b"):
        observe(store, account, 95, 10)
    body = {"id": str(uuid.uuid4()), "project": "test", "excluded": ["b"]}
    assert client.post("/cli/runs", headers=HEADERS, json=body).status_code == 503
    result = client.post("/cli/runs", headers=HEADERS, json={**body, "priority": True})
    assert result.status_code == 200
    assert result.json()["account"] == "a"
    assert "priority_reserve" in result.json()["reason"]


def test_dashboard_routing_controls_are_authenticated_scoped_and_validate():
    calls = []

    def routing(method, body, *, preview):
        calls.append((method, body, preview))
        return {"policy": body} if method == "PUT" else {"ok": True}

    app = create_dashboard_app(
        team="test",
        audience="test",
        validator=SimpleNamespace(check=lambda token: token == "signed"),
        source=SimpleNamespace(routing=routing),
    )
    headers = {"Cf-Access-Jwt-Assertion": "signed"}
    ask = {**headers, "X-LocalRouter-Dashboard": "routing"}
    with TestClient(app) as client:
        for path in ("/routing", "/assets/routing.js", "/api/routing"):
            assert client.get(path).status_code == 403
            assert client.get(path, headers=headers).status_code == 200
        assert client.put("/api/routing", headers=headers, json={}).status_code == 403
        assert (
            client.put(
                "/api/routing", headers={**ask, "Origin": "https://evil.example"}, json={}
            ).status_code
            == 403
        )
        assert (
            client.put("/api/routing", headers=ask, json={"five_hour_reserve": 101}).status_code
            == 422
        )
        assert client.put("/api/routing", headers=ask, json={"mode": "weekly"}).status_code == 200
        assert calls[-1] == ("PUT", RoutingPolicy(mode="weekly").model_dump(), False)
        assert client.post("/api/routing/preview", headers=ask, json={}).status_code == 200
        assert calls[-1] == ("POST", {"provider": "claude", "policy": None}, True)
        assert client.post("/admin/routing", headers=ask, json={}).status_code == 404


def test_dashboard_source_uses_only_fixed_routing_routes(monkeypatch):
    import io
    import json

    source = StatsSource("http://localrouter:8787", "private-token")
    calls = []

    def fetch(request, timeout):
        calls.append(request)
        return io.BytesIO(b'{"ok": true}')

    monkeypatch.setattr(source.opener, "open", fetch)
    source.routing("PUT", {"mode": "weekly"})
    assert calls[-1].full_url == "http://localrouter:8787/admin/routing"
    assert calls[-1].get_method() == "PUT"
    assert json.loads(calls[-1].data) == {"mode": "weekly"}
    source.routing("POST", {}, preview=True)
    assert calls[-1].full_url == "http://localrouter:8787/admin/routing/preview"


@pytest.mark.parametrize("priority,expected,calls", [(False, 503, 1), (True, 200, 2)])
def test_structured_repair_cannot_bypass_new_reserve(settings, priority, expected, calls):
    class Adapter:
        calls = 0

        async def run(self, *args, **kwargs):
            self.calls += 1
            yield {"type": "text", "text": "invalid" if self.calls == 1 else '{"ok":true}'}
            yield {
                "type": "rate_limit",
                "data": {
                    "unifiedWindows": {
                        "five_hour": {"utilization": 0.95, "resetsAt": time.time() + 600}
                    }
                },
            }
            yield {"type": "result", "session": "native-session", "usage": {"output_tokens": 1}}

    adapter = Adapter()
    with TestClient(create_app(settings, TOKEN, adapter)) as client:
        result = post(client, priority=priority, response_format={"type": "json_object"})
        assert result.status_code == expected
        assert adapter.calls == calls


def test_reserve_retry_after_waits_for_all_blocking_windows(client):
    store = client.app.state.service.store
    for account in ("a", "b"):
        store.observe(account, "five_hour", 95, time.time() + 60, "test")
        store.observe(account, "seven_day", 95, time.time() + 600, "test")
    assert 590 <= int(post(client).headers["retry-after"]) <= 600


def test_retry_after_accounts_for_reserve_after_exhausted_window_resets(client):
    store = client.app.state.service.store
    for account in ("a", "b"):
        store.observe(account, "five_hour", 100, time.time() + 60, "test")
        store.observe(account, "seven_day", 95, time.time() + 600, "test")
    assert 590 <= int(post(client).headers["retry-after"]) <= 600
    assert 50 <= int(post(client, priority=True).headers["retry-after"]) <= 60
