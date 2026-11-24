import asyncio
import os
import sys
import time
from contextlib import aclosing

import pytest
from conftest import HEADERS, TOKEN, FakeAdapter, payload
from fastapi.testclient import TestClient

from localrouter.app import create_app
from localrouter.errors import GatewayError
from localrouter.process import json_lines
from localrouter.routing import Router
from localrouter.schemas import ChatRequest
from localrouter.service import Service
from localrouter.store import Store


def make_service(settings, adapter):
    settings.state_dir.mkdir()
    store = Store(os.environ["DATABASE_URL"])
    return Service(settings, store, adapter)


async def test_busy_queue_timeout_and_cancellation(settings):
    adapter = FakeAdapter()
    adapter.delay = 10
    settings.max_queue = 0
    service = make_service(settings, adapter)
    job = await service.start(ChatRequest(**payload()))
    await asyncio.sleep(0)
    with pytest.raises(GatewayError, match="queue is full"):
        await service.start(ChatRequest(**payload()))
    await job.close()
    assert service.pending == 0
    assert not service.busy
    assert service.store.request(job.id)["state"] == "interrupted"
    service.store.close()


async def test_interrupted_session_rebuilt(settings):
    adapter = FakeAdapter()
    service = make_service(settings, adapter)
    messages = payload()["messages"]
    first = await service.start(ChatRequest(**payload()))
    while (event := await first.next())["type"] != "done":
        pass
    messages += [
        event["response"]["choices"][0]["message"],
        {"role": "user", "content": "followup"},
    ]
    adapter.delay = 10
    second = await service.start(ChatRequest(**payload(messages=messages)), first.conversation)
    await asyncio.sleep(0.01)
    await second.close()
    assert service.store.conversation(first.conversation)["dirty"]
    adapter.delay = 0
    third = await service.start(ChatRequest(**payload(messages=messages)), first.conversation)
    while (await third.next())["type"] != "done":
        pass
    assert adapter.calls[-1][3] is None
    await service.close()
    service.store.close()


async def test_queued_request_times_out(settings):
    settings.queue_timeout = 0.02
    adapter = FakeAdapter()
    adapter.delay = 10
    service = make_service(settings, adapter)
    first = await service.start(ChatRequest(**payload()))
    with pytest.raises(GatewayError) as exc:
        await service.start(ChatRequest(**payload()))
    assert exc.value.code == "queue_timeout"
    await first.close()
    assert service.pending == 0
    service.store.close()


def test_partial_stream_failure_does_not_retry(settings):
    class Partial:
        calls = 0

        async def run(self, *args, **kwargs):
            self.calls += 1
            yield {"type": "text", "text": "partial"}
            raise GatewayError("rate_limit", "exhausted", 503)

    adapter = Partial()
    with TestClient(create_app(settings, TOKEN, adapter)) as client:
        result = client.post("/v1/chat/completions", headers=HEADERS, json=payload(stream=True))
        assert "partial" in result.text
        assert "rate_limit" in result.text
        assert '"finish_reason": "stop"' not in result.text
        assert adapter.calls == 1


def test_request_body_limit(settings):
    settings.max_body_bytes = 1024
    with TestClient(create_app(settings, TOKEN, FakeAdapter())) as client:
        result = client.post(
            "/v1/chat/completions",
            headers=HEADERS,
            json=payload(messages=[{"role": "user", "content": "x" * 2000}]),
        )
        assert result.status_code == 413


async def test_subprocess_cleanup_on_generator_close(tmp_path):
    code = 'import json,os,time; print(json.dumps({"pid":os.getpid()}),flush=True); time.sleep(60)'
    stream = json_lines(
        [sys.executable, "-c", code], env=os.environ.copy(), cwd=tmp_path, stdin="", timeout=5
    )
    event = await anext(stream)
    await stream.aclose()
    with pytest.raises(ProcessLookupError):
        os.kill(event["pid"], 0)


async def test_subprocess_timeout_and_malformed_output(tmp_path):
    for code, expected in [
        ("import time; time.sleep(60)", "request_timeout"),
        ('print("invalid")', "invalid_cli_output"),
    ]:
        with pytest.raises(GatewayError) as exc:
            async with aclosing(
                json_lines(
                    [sys.executable, "-c", code],
                    env=os.environ.copy(),
                    cwd=tmp_path,
                    stdin="",
                    timeout=0.1,
                )
            ) as events:
                async for _ in events:
                    pass
        assert exc.value.code == expected


def test_stale_exhaustion_stays_blocked(settings):
    settings.state_dir.mkdir()
    store = Store(os.environ["DATABASE_URL"])
    store.observe("a", "five_hour", 100, time.time() + 100, "manual")
    store.db.execute("UPDATE quota SET observed=0")
    store.db.commit()
    account, _ = Router(settings, store).select(settings.models[0], pinned="a")
    assert account.id == "b"
    store.close()


async def test_cancel_before_worker_starts_releases_admission(settings):
    service = make_service(settings, FakeAdapter())
    job = await service.start(ChatRequest(**payload()))
    await job.close()
    assert not service.busy
    assert service.pending == 0
    service.store.close()


def test_live_quota_event_shape(settings):
    service = make_service(settings, FakeAdapter())
    reset = time.time() + 3600
    service.observe_event(
        "a",
        {
            "status": "rejected",
            "rateLimitType": "five_hour",
            "resetsAt": reset,
            "unifiedWindows": {
                "five_hour": {"utilization": 1.01, "resetsAt": reset, "status": "rejected"},
                "seven_day": {"utilization": 0.64, "resetsAt": reset + 86400, "status": "allowed"},
            },
        },
    )
    quota = {q["window"]: q["used"] for q in service.store.quotas("a")}
    assert quota == {"five_hour": 100, "seven_day": 64}
    account, _ = service.router.select(settings.models[0])
    assert account.id == "b"
    service.store.close()


def test_history_survives_restart(settings):
    adapter = FakeAdapter()
    body = payload()
    with TestClient(create_app(settings, TOKEN, adapter)) as client:
        first = client.post("/v1/chat/completions", headers=HEADERS, json=body)
        cid = first.headers["x-conversation-id"]
        body["messages"] += [
            first.json()["choices"][0]["message"],
            {"role": "user", "content": "again"},
        ]
    with TestClient(create_app(settings, TOKEN, adapter)) as client:
        response = client.post(
            "/v1/chat/completions", headers={**HEADERS, "X-Conversation-ID": cid}, json=body
        )
        assert response.status_code == 200
        assert adapter.calls[-1][3] == "session-1"


def test_state_directory_has_single_owner(settings):
    with TestClient(create_app(settings, TOKEN, FakeAdapter())):
        with pytest.raises(RuntimeError, match="Another LocalRouter"):
            with TestClient(create_app(settings, TOKEN, FakeAdapter())):
                pass


async def test_deadline_releases_request_slot(settings):
    settings.request_timeout = 0.02
    adapter = FakeAdapter()
    adapter.delay = 10
    service = make_service(settings, adapter)
    job = await service.start(ChatRequest(**payload()))
    with pytest.raises(GatewayError) as exc:
        await job.next()
    assert exc.value.code == "request_timeout"
    assert service.pending == 0
    assert service.store.request(job.id)["state"] == "interrupted"
    service.store.close()


async def test_per_app_concurrency_leaves_room_for_other_apps(settings):
    settings.concurrency = 3
    settings.app_concurrency = 2
    settings.max_queue = 1
    settings.queue_timeout = 0.05
    adapter = FakeAdapter()
    adapter.delay = 10
    service = make_service(settings, adapter)
    heavy = [await service.start(ChatRequest(**payload()), project="heavy") for _ in range(2)]
    # The busy app's next request waits on its own cap, then times out...
    with pytest.raises(GatewayError) as exc:
        await service.start(ChatRequest(**payload()), project="heavy")
    assert exc.value.code == "queue_timeout"
    assert "this app's slots" in exc.value.message
    # ...while another app still gets the remaining global slot at once.
    other = await service.start(ChatRequest(**payload()), project="other")
    # The global cap still applies across apps.
    with pytest.raises(GatewayError) as exc:
        await service.start(ChatRequest(**payload()), project="third")
    assert exc.value.code == "queue_timeout"
    assert "all 3 are busy" in exc.value.message
    for job in (*heavy, other):
        await job.close()
    assert service.pending == 0
    assert service.apps == {}
    assert service.semaphore._value == 3
    service.store.close()


async def test_queue_full_is_per_app(settings):
    settings.concurrency = 2
    settings.app_concurrency = 1
    settings.max_queue = 0
    adapter = FakeAdapter()
    adapter.delay = 10
    service = make_service(settings, adapter)
    first = await service.start(ChatRequest(**payload()), project="a")
    with pytest.raises(GatewayError, match="queue is full for app 'a'"):
        await service.start(ChatRequest(**payload()), project="a")
    second = await service.start(ChatRequest(**payload()), project="b")
    await first.close()
    await second.close()
    assert service.apps == {}
    service.store.close()
