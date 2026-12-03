import asyncio
import os

import pytest
from fastapi.testclient import TestClient

from localrouter import sqlpg
from localrouter.app import create_app
from localrouter.config import Account, Model, Settings

TOKEN = "test-token-that-is-at-least-24-characters"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class FakeAdapter:
    def __init__(self):
        self.calls = []
        self.failures = {}
        self.delay = 0
        self.outputs = []  # the output spec each call received
        self.replies = []  # texts to answer with, in order; then "Hello world"
        self.rate_limits = {}  # account id -> rate_limit event data to report

    async def run(self, account, model, messages, session, output=None, **kwargs):
        self.calls.append((account.id, model.id, messages, session))
        self.outputs.append(output)
        if account.id in self.failures:
            raise self.failures[account.id]
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.replies:
            yield {"type": "text", "text": self.replies.pop(0)}
        else:
            yield {"type": "text", "text": "Hello"}
            yield {"type": "text", "text": " world"}
        if account.id in self.rate_limits:
            yield {"type": "rate_limit", "data": self.rate_limits[account.id]}
        yield {
            "type": "result",
            "session": session or f"session-{len(self.calls)}",
            "usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 20,
                "output_tokens": 2,
            },
        }


@pytest.fixture
def settings(tmp_path):
    return Settings(
        state_dir=tmp_path / "state",
        discover_models=False,
        accounts=[
            Account(id="a", config_dir=tmp_path / "a"),
            Account(id="b", config_dir=tmp_path / "b"),
        ],
        models=[
            Model(id="claude/test", provider="claude", cli_model="test"),
            Model(id="codex/test", provider="codex", cli_model="test"),
        ],
    )


@pytest.fixture
def adapter():
    return FakeAdapter()


@pytest.fixture
def client(settings, adapter):
    with TestClient(create_app(settings, TOKEN, adapter)) as client:
        yield client


def payload(**kwargs):
    return {"model": "claude/test", "messages": [{"role": "user", "content": "Hi"}], **kwargs}


@pytest.fixture(autouse=True)
def database(monkeypatch):
    """A new Postgres database per test as DATABASE_URL (TEST_DATABASE_URL: a role that may create
    databases, the shared server's `tester`); dropped afterwards."""
    base = os.environ.get("TEST_DATABASE_URL")
    if not base:
        pytest.skip("TEST_DATABASE_URL is not set")
    url = sqlpg.create_test_database(base, "test_localrouter")
    monkeypatch.setenv("DATABASE_URL", url)
    yield url
    sqlpg.drop_test_database(base, url)
