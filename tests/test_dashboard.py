import time
from types import SimpleNamespace
from urllib.error import URLError

import jwt
import pytest
from conftest import HEADERS
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from localrouter.dashboard import AccessValidator, StatsSource, create_dashboard_app


@pytest.fixture
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def test_access_validates_signature_audience_issuer_and_lifetime(signing_key):
    validator = AccessValidator("example.cloudflareaccess.com", "dashboard-audience")
    validator.keys = SimpleNamespace(
        get_signing_key_from_jwt=lambda token: SimpleNamespace(key=signing_key.public_key())
    )
    claims = {
        "iss": validator.issuer,
        "aud": ["dashboard-audience"],
        "exp": time.time() + 600,
        "nbf": time.time() - 1,
    }
    assert validator.check(jwt.encode(claims, signing_key, algorithm="RS256"))
    for fields in (
        {"aud": "another-app"},
        {"iss": "https://attacker.example"},
        {"exp": time.time() - 60},
        {"nbf": time.time() + 300},
    ):
        assert not validator.check(jwt.encode({**claims, **fields}, signing_key, algorithm="RS256"))
    no_expiry = {key: value for key, value in claims.items() if key != "exp"}
    assert not validator.check(jwt.encode(no_expiry, signing_key, algorithm="RS256"))
    assert not validator.check(jwt.encode(claims, "a-long-but-wrong-key" * 4, algorithm="HS256"))
    assert not validator.check("not-a-jwt")
    assert not validator.check("")


def test_dashboard_refuses_missing_access_configuration():
    with pytest.raises(ValueError):
        create_dashboard_app(team="", audience="")
    with pytest.raises(ValueError):
        AccessValidator("attacker.example/keys", "aud")
    with pytest.raises(ValueError):
        create_dashboard_app(local=True, extra_script="http://insecure.example/w.js")


def test_local_dashboard_has_no_sign_in_and_answers_only_loopback():
    source = SimpleNamespace(snapshot=lambda days: {"rows": [], "accounts": []})
    app = create_dashboard_app(local=True, source=source)
    with TestClient(app) as remote:
        assert remote.get("/healthz").status_code == 200
        assert remote.get("/").status_code == 403
        assert remote.get("/api/usage").status_code == 403
    with TestClient(app, client=("127.0.0.1", 50000)) as local:
        page = local.get("/")
        assert page.status_code == 200
        assert "Local only" in page.text and "Sign out" not in page.text
        assert 'rel="apple-touch-icon" href="/assets/icon-180.png"' in page.text
        assert local.get("/assets/icon-180.png").headers["content-type"] == "image/png"
        assert "<!--" not in page.text.split("<body>")[0].split("<title>")[1]
        csp = page.headers["Content-Security-Policy"]
        assert "script-src 'self';" in csp and "frame-src 'none';" in csp
        assert local.get("/api/usage").status_code == 200
    with TestClient(app, client=("::ffff:127.0.0.1", 50000)) as mapped:
        assert mapped.get("/").status_code == 200


def test_dashboard_is_a_read_only_origin_with_a_fixed_stats_source():
    class Source:
        calls = []

        def snapshot(self, days):
            self.calls.append(days)
            return {"rows": [], "accounts": [], "granularity": "day"}

    source = Source()
    app = create_dashboard_app(
        team="test",
        audience="aud",
        source=source,
        validator=SimpleNamespace(check=lambda token: token == "signed-test"),
        extra_script="https://widgets.example/widget.js",
        touch_icon="https://icons.example/app-180.png",
    )
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        for path in ("/", "/assets/app.js", "/api/usage"):
            assert client.get(path).status_code == 403
        headers = {"Cf-Access-Jwt-Assertion": "signed-test"}
        page = client.get("/", headers=headers)
        assert page.status_code == 200 and "Token activity" in page.text
        csp = page.headers["Content-Security-Policy"]
        assert "script-src 'self' https://widgets.example;" in csp
        assert "frame-src https://widgets.example;" in csp
        assert '<script src="https://widgets.example/widget.js" defer>' in page.text
        assert "Protected by Cloudflare Access" in page.text and "Sign out" in page.text
        assert 'rel="apple-touch-icon" href="https://icons.example/app-180.png"' in page.text
        assert "frame-ancestors 'none'" in csp
        assert page.headers["Cache-Control"] == "no-store"
        for path in (
            "/assets/app.js",
            "/assets/data.mjs",
            "/assets/style.css",
            "/assets/vendor/chart.umd.js",
        ):
            assert client.get(path, headers=headers).status_code == 200
        assert client.get("/api/usage?days=all", headers=headers).status_code == 200
        assert source.calls == ["all"]
        assert client.get("/api/usage?days=123456", headers=headers).status_code == 422
        for path in (
            "/admin/accounts",
            "/cli/accounts",
            "/api/v1/chat/completions",
            "/assets/../dashboard.py",
        ):
            assert client.get(path, headers=headers).status_code == 404
        assert client.post("/api/usage", headers=headers, json={}).status_code == 405


def test_dashboard_fails_gracefully_without_leaking_upstream_details():
    def unavailable(days):
        raise URLError("private details / credential / database")

    app = create_dashboard_app(
        team="test",
        audience="aud",
        validator=SimpleNamespace(check=lambda token: True),
        source=SimpleNamespace(snapshot=unavailable),
    )
    with TestClient(app) as client:
        response = client.get("/api/usage")
        assert response.status_code == 503 and "private details" not in response.text


def test_stats_source_is_bounded_to_the_read_only_endpoint(monkeypatch):
    import io
    import json

    source = StatsSource("http://localrouter:8787", "private-test-token")
    calls = []

    def fetch(request, timeout):
        calls.append(request)
        return io.BytesIO(json.dumps({"rows": []}).encode())

    monkeypatch.setattr(source.opener, "open", fetch)
    assert source.snapshot("7") == {"rows": []}
    assert calls[0].full_url == "http://localrouter:8787/admin/dashboard?days=7"
    assert calls[0].get_method() == "GET"
    assert calls[0].get_header("Authorization") == "Bearer private-test-token"


def test_private_snapshot_uses_24_hour_buckets_and_only_aggregates(client):
    store = client.app.state.service.store
    now = time.time()
    store.usage.record("my-agent", "claude/sonnet", "a", {"input_tokens": 5}, now=now - 3600 * 20)
    store.usage.record("my-agent", "claude/sonnet", "a", {"output_tokens": 3}, now=now)
    store.usage.record("old", "claude/sonnet", "a", {"output_tokens": 100}, now=now - 3600 * 26)
    assert client.get("/admin/dashboard").status_code == 401
    response = client.get("/admin/dashboard?days=1", headers=HEADERS)
    data = response.json()
    assert response.status_code == 200
    assert data["granularity"] == "hour"
    assert data["generated_at"] - data["since"] >= 23 * 3600
    assert sum(row["requests"] for row in data["rows"]) == 2
    assert sum(row["total_tokens"] for row in data["rows"]) == 8
    assert all("config_dir" not in account for account in data["accounts"])
    assert client.get("/admin/dashboard?days=all", headers=HEADERS).status_code == 200
    assert client.get("/admin/dashboard?days=bad", headers=HEADERS).status_code == 400
