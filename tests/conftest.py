import asyncio

import pytest
from fastapi.testclient import TestClient

from localrouter.app import create_app
from localrouter.config import Account, Model, Settings

TOKEN = "test-token-that-is-at-least-24-characters"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class FakeAdapter:
    def __init__(self):
        self.calls = []
        self.failures = {}
        self.delay = 0

    async def run(self, account, model, messages, session):
        self.calls.append((account.id, model.id, messages, session))
        if account.id in self.failures:
            raise self.failures[account.id]
        if self.delay:
            await asyncio.sleep(self.delay)
        yield {"type": "text", "text": "Hello"}
        yield {"type": "text", "text": " world"}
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
