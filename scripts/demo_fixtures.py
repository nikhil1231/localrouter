"""Generate the public demo's data with the real backend.

Seeds a throwaway Postgres database with a synthetic but realistic history (five calling apps,
three subscriptions, four months), then saves exactly what the real API returns for each
dashboard period. The demo site replays these files, shifted to the visitor's clock.

    TEST_DATABASE_URL=postgresql://... uv run python scripts/demo_fixtures.py

TEST_DATABASE_URL is a role that may create databases (the same one the tests use).
"""

import json
import math
import os
import random
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from localrouter import sqlpg
from localrouter.app import create_app
from localrouter.config import Account, Model, Settings

OUT = Path(__file__).resolve().parent.parent / "demo" / "fixtures"
TOKEN = "demo-token-that-is-at-least-24-characters"
DAYS = 120
SEED = 20261207

# app -> (requests per weekday, preferred models with weights, typical input/output tokens)
APPS = {
    "research-agent": (
        34,
        {"anthropic/claude-opus-5.5": 3, "anthropic/claude-sonnet-5.5": 5},
        (42_000, 2_400),
    ),
    "inbox-triage": (55, {"claude/haiku": 6, "anthropic/claude-sonnet-5.5": 1}, (3_200, 180)),
    "code-review-bot": (
        18,
        {"codex/gpt-6-astra": 4, "anthropic/claude-sonnet-5.5": 2},
        (28_000, 1_600),
    ),
    "nightly-digest": (6, {"anthropic/claude-sonnet-5.5": 1}, (64_000, 3_000)),
    "notes-search": (26, {"claude/haiku": 2, "codex/gpt-6-astra": 1}, (9_000, 420)),
}
POLICIES = [
    {},
    {"mode": "five_hour"},
    {"mode": "weekly"},
    {"mode": "custom", "five_hour_weight": 0.8},
    {"mode": "least_recently_used"},
    {"five_hour_reserve": 40, "seven_day_reserve": 30},  # personal account enters the reserve
    {"five_hour_reserve": 80, "seven_day_reserve": 70},  # both do
    {"reserve_enabled": False, "unknown_quota": "block_normal"},
]
ACCOUNTS = {"claude": ["claude-personal", "claude-work"], "codex": ["codex"]}


def settings(state):
    return Settings(
        state_dir=state,
        discover_models=False,
        accounts=[
            Account(id="claude-personal", provider="claude", config_dir=state / "a"),
            Account(id="claude-work", provider="claude", config_dir=state / "b"),
            Account(id="codex", provider="codex", config_dir=state / "c"),
            Account(id="agy", provider="agy", config_dir=state / "d", enabled=False),
        ],
        models=[
            Model(
                id="anthropic/claude-sonnet-5.5", provider="claude", cli_model="claude-sonnet-5-5"
            ),
            Model(id="anthropic/claude-opus-5.5", provider="claude", cli_model="claude-opus-5-5"),
            Model(id="claude/haiku", provider="claude", cli_model="haiku"),
            Model(id="codex/gpt-6-astra", provider="codex", cli_model="gpt-6-astra"),
        ],
    )


def seed(store, now, rng):
    start = now - DAYS * 86400
    for day in range(DAYS):
        growth = 0.45 + 0.55 * day / DAYS  # adoption grows over the period
        for app, (per_day, models, (inp, out)) in APPS.items():
            weekday = time.gmtime(start + day * 86400).tm_wday
            volume = per_day * growth * (0.35 if weekday >= 5 else 1.0)
            if app == "nightly-digest":
                volume = per_day  # a scheduled job: steady
            for _ in range(int(rng.gauss(volume, volume * 0.2)) if volume > 1 else 1):
                hour = 2 if app == "nightly-digest" else rng.choice(range(7, 23))
                when = start + day * 86400 + hour * 3600 + rng.randrange(3600)
                if when >= now:
                    continue
                model = rng.choices(list(models), weights=models.values())[0]
                provider = "codex" if model.startswith("codex/") else "claude"
                account = rng.choice(ACCOUNTS[provider])
                size = math.exp(rng.gauss(0, 0.6))
                total_in = int(inp * size)
                cached = (
                    int(total_in * rng.uniform(0.55, 0.92))
                    if provider == "claude"
                    else int(total_in * rng.uniform(0.2, 0.6))
                )
                written = (
                    int((total_in - cached) * rng.uniform(0.3, 0.7)) if provider == "claude" else 0
                )
                usage = {
                    "input_tokens": total_in - cached - written,
                    "cache_read_input_tokens": cached,
                    "cache_creation_input_tokens": written,
                    "output_tokens": int(out * math.exp(rng.gauss(0, 0.5))),
                }
                error = rng.random() < 0.012
                duration = max(0.8, rng.gauss(4 + usage["output_tokens"] / 160, 2))
                store.usage.record(
                    app, model, account, usage, error=error, duration=duration, now=when
                )
    store.usage.compact(now=now)
    # Quota as the CLIs report it: the personal account is busier this week than the work one.
    for account, five, week in (("claude-personal", 63, 71), ("claude-work", 22, 38)):
        store.observe(account, "five_hour", five, now + 2 * 3600 + 900, "claude_rate_limit_event")
        store.observe(
            account, "seven_day", week, now + 3 * 86400 + 5 * 3600, "claude_rate_limit_event"
        )
        store.touch(account)


def main():
    base = os.environ.get("TEST_DATABASE_URL")
    if not base:
        sys.exit("Set TEST_DATABASE_URL to a Postgres role that may create databases.")
    url = sqlpg.create_test_database(base, "localrouter_demo")
    os.environ["DATABASE_URL"] = url
    try:
        state = Path(os.environ.get("TMPDIR", "/tmp")) / f"localrouter-demo-{os.getpid()}"
        app = create_app(settings(state), TOKEN, adapter=object())
        headers = {"Authorization": f"Bearer {TOKEN}"}
        with TestClient(app) as client:
            now = time.time()
            seed(app.state.service.store, now, random.Random(SEED))
            OUT.mkdir(parents=True, exist_ok=True)
            for days in ("1", "7", "30", "90", "365", "all"):
                body = client.get(f"/admin/dashboard?days={days}", headers=headers).json()
                (OUT / f"usage-{days}.json").write_text(json.dumps(body, separators=(",", ":")))
            routing = client.get("/admin/routing", headers=headers).json()
            (OUT / "routing.json").write_text(json.dumps(routing, indent=1))
            # The real router's previews for a spread of policies: the demo's JavaScript port of
            # the router is tested against these (tests/test_demo_router.mjs).
            cases = []
            for policy in POLICIES:
                for provider in ("claude", "codex"):
                    body = {"provider": provider, "policy": policy}
                    result = client.post("/admin/routing/preview", headers=headers, json=body)
                    cases.append({"provider": provider, "now": time.time(), **result.json()})
            (OUT / "preview-cases.json").write_text(json.dumps(cases, indent=1))
        print(f"Wrote demo fixtures to {OUT}")
    finally:
        sqlpg.drop_test_database(base, url)


if __name__ == "__main__":
    main()
