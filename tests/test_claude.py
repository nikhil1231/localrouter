import pytest

from localrouter import claude
from localrouter.claude import ClaudeAdapter, account_env, command, make_prompt
from localrouter.errors import GatewayError


@pytest.fixture
def fake_auth(monkeypatch):
    async def authenticated(*args):
        return {"authMethod": "claude.ai"}

    monkeypatch.setattr("localrouter.auth.auth_status", authenticated)


async def collect(settings, monkeypatch, events):
    async def source(*args, **kwargs):
        for event in events:
            yield event

    monkeypatch.setattr(claude, "json_lines", source)
    return [
        event
        async for event in ClaudeAdapter(settings).run(
            settings.accounts[0], settings.models[0], [{"role": "user", "content": "hi"}], None
        )
    ]


async def test_native_deltas_and_final_are_not_duplicated(settings, monkeypatch, fake_auth):
    events = [
        {
            "type": "system",
            "subtype": "init",
            "session_id": "session",
            "tools": [],
            "apiKeySource": "none",
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "thinking_delta", "thinking": "private"},
            },
        },
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "Hello"},
            },
        },
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Hello"}]}},
        {
            "type": "result",
            "subtype": "success",
            "result": "Hello",
            "session_id": "session",
            "usage": {},
        },
    ]
    result = await collect(settings, monkeypatch, events)
    assert result == [
        {"type": "text", "text": "Hello"},
        {"type": "result", "session": "session", "usage": {}, "native_finish_reason": "end_turn"},
    ]


@pytest.mark.parametrize(
    "events,code",
    [
        ([{"type": "system", "subtype": "init", "tools": ["Bash"]}], "isolation_failed"),
        (
            [{"type": "system", "subtype": "init", "apiKeySource": "environment"}],
            "authentication_mode",
        ),
        ([{"type": "assistant", "error": "rate_limit"}], "rate_limit"),
        (
            [{"type": "result", "is_error": True, "subtype": "error_during_execution"}],
            "provider_error",
        ),
        (
            [{"type": "rate_limit_event", "rate_limit_info": {"isUsingOverage": True}}],
            "billing_error",
        ),
        ([], "missing_result"),
    ],
)
async def test_cli_failures_are_not_answers(settings, monkeypatch, fake_auth, events, code):
    with pytest.raises(GatewayError) as exc:
        await collect(settings, monkeypatch, events)
    assert exc.value.code == code


def test_account_environment_excludes_api_credentials(settings, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "secret")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "other-account")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    env = account_env(settings.accounts[0])
    assert not any("TOKEN" in key or "API_KEY" in key or "BEDROCK" in key for key in env)
    assert env["CLAUDE_CONFIG_DIR"] == str(settings.accounts[0].config_dir)


def test_resume_uses_only_new_turn():
    messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
        {"role": "user", "content": "second"},
    ]
    assert make_prompt(messages, True) == "second"
    assert "first" in make_prompt(messages, False)
    args = command("claude", "sonnet", "explicit-session", "system")
    assert args[args.index("--resume") + 1] == "explicit-session"
    assert "--continue" not in args
    assert "--bare" not in args
    assert args[args.index("--tools") + 1] == ""


async def test_argument_too_long_is_the_requests_fault(tmp_path, monkeypatch):
    import errno

    from localrouter import process

    async def too_big(*args, **kwargs):
        raise OSError(errno.E2BIG, "Argument list too long")

    monkeypatch.setattr(process.asyncio, "create_subprocess_exec", too_big)
    with pytest.raises(GatewayError) as caught:
        async for _ in process.json_lines(["x"], env={}, cwd=tmp_path, stdin="", timeout=5):
            pass
    assert (caught.value.code, caught.value.status, caught.value.cooldown) == (
        "request_too_large",
        413,
        0,
    )


async def test_missing_binary_still_cools_the_account(tmp_path):
    from localrouter import process

    with pytest.raises(GatewayError) as caught:
        async for _ in process.json_lines(
            [str(tmp_path / "missing")], env={}, cwd=tmp_path, stdin="", timeout=5
        ):
            pass
    assert caught.value.code == "cli_unavailable"
    assert caught.value.cooldown > 0
