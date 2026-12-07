# Contributing

Thanks for taking a look. Issues and pull requests are welcome.

- **Setup:** `uv sync`, then point `TEST_DATABASE_URL` at a Postgres role that may create databases.
  Each test gets a throwaway database.
- **Before a PR:** `uv run pytest -q`, `node --test tests/*.mjs`, `uv run ruff check .` and
  `uv run ruff format --check .`. CI runs the same checks.
- **Dashboard changes:** if you change what the API returns, regenerate the demo data with
  `uv run python scripts/demo_fixtures.py`. If you change `routing.py`, update `demo/router.mjs`;
  `tests/test_demo_router.mjs` will tell you whether they still agree.
- **Scope:** LocalRouter drives the official CLIs and never handles their credentials. Please don't
  propose features that extract or reuse subscription tokens, or that share one person's
  subscription with others. See the README's terms section.
