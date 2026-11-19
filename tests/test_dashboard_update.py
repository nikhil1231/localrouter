import json
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from localrouter.dashboard import create_dashboard_app

ACCESS = {"Cf-Access-Jwt-Assertion": "signed-test"}
ASK = {**ACCESS, "X-LocalRouter-Dashboard": "update"}


def client(update_dir):
    app = create_dashboard_app(
        team="test",
        audience="aud",
        source=SimpleNamespace(),
        validator=SimpleNamespace(check=lambda token: token == "signed-test"),
        update_dir=update_dir,
    )
    return TestClient(app)


def test_disabled_without_a_directory():
    with client(None) as c:
        assert c.get("/api/update", headers=ACCESS).json() == {"enabled": False}
        assert c.post("/api/update", headers=ASK).status_code == 404


def test_needs_access_and_the_dashboard_header(tmp_path):
    with client(tmp_path) as c:
        assert c.get("/api/update").status_code == 403
        assert (
            c.post("/api/update", headers={"X-LocalRouter-Dashboard": "update"}).status_code == 403
        )
        assert c.post("/api/update", headers=ACCESS).status_code == 403
        assert (
            c.post("/api/update", headers={**ASK, "Origin": "https://evil.example"}).status_code
            == 403
        )
        assert not (tmp_path / "request").exists()


def test_request_is_queued_once(tmp_path):
    with client(tmp_path) as c:
        assert c.get("/api/update", headers=ACCESS).json()["state"] == "idle"
        first = c.post("/api/update", headers={**ASK, "Origin": "http://testserver"})
        assert first.status_code == 202 and first.json()["state"] == "queued"
        assert (tmp_path / "request").exists()
        assert c.post("/api/update", headers=ASK).status_code == 409


def test_reports_the_hosts_status(tmp_path):
    now = time.time()
    status = {
        "state": "running",
        "started_at": now,
        "from": "a" * 40,
        "to": "b" * 40,
        "log": ["x"] * 99,
    }
    (tmp_path / "status.json").write_text(json.dumps(status))
    with client(tmp_path) as c:
        body = c.get("/api/update", headers=ACCESS).json()
        assert body["state"] == "running" and body["to"] == "b" * 12 and len(body["log"]) == 30
        assert c.post("/api/update", headers=ASK).status_code == 409
        status |= {"state": "done", "finished_at": now}
        (tmp_path / "status.json").write_text(json.dumps(status))
        assert c.get("/api/update", headers=ACCESS).json()["state"] == "done"
        status |= {"state": "running", "started_at": now - 3 * 3600}
        (tmp_path / "status.json").write_text(json.dumps(status))
        assert c.get("/api/update", headers=ACCESS).json()["state"] == "failed"


def test_garbage_status_is_idle(tmp_path):
    (tmp_path / "status.json").write_text("not json")
    with client(tmp_path) as c:
        assert c.get("/api/update", headers=ACCESS).json()["state"] == "idle"
