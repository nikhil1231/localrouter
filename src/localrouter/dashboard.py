"""Access-protected web origin with narrowly scoped routing controls."""

import asyncio
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import jwt
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from .config import RoutingPolicy
from .routing_routes import PreviewRequest

WEB = Path(__file__).with_name("web")
WIDGET = "https://widgets.example.com"  # the Widget button (script) and its panel (frame)
ASSETS = {
    "app.js": "application/javascript",
    "data.mjs": "application/javascript",
    "routing.js": "application/javascript",
    "style.css": "text/css",
    "icon.svg": "image/svg+xml",
    "vendor/chart.umd.js": "application/javascript",
    "vendor/Chart.js-LICENSE.md": "text/plain",
}


class AccessValidator:
    def __init__(self, team, audience):
        if not re.fullmatch(r"[a-z0-9-]+\.cloudflareaccess\.com", team) or not audience:
            raise ValueError(
                "Dashboard requires its Cloudflare Access team and application audience"
            )
        self.issuer, self.audience = f"https://{team}", audience
        self.keys = jwt.PyJWKClient(self.issuer + "/cdn-cgi/access/certs", timeout=5, lifespan=3600)
        self.lock = threading.Lock()

    def check(self, token):
        if not token or len(token) > 16384:
            return False
        try:
            with self.lock:
                key = self.keys.get_signing_key_from_jwt(token)
            jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                audience=self.audience,
                issuer=self.issuer,
                leeway=30,
                options={"require": ["exp", "iss", "aud"]},
            )
            return True
        except (jwt.PyJWTError, OSError, ValueError):
            return False


class StatsSource:
    def __init__(self, base, token=None):
        parsed = urlsplit(base)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Invalid dashboard source URL")
        self.base, self.token = base.rstrip("/"), token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def snapshot(self, days):
        headers = {"Authorization": "Bearer " + self.token} if self.token else {}
        request = urllib.request.Request(
            self.base + "/admin/dashboard?" + urlencode({"days": days}), headers=headers
        )
        with self.opener.open(request, timeout=10) as response:
            body = response.read(16_000_001)
        if len(body) > 16_000_000:
            raise ValueError("Statistics response exceeded size limit")
        return json.loads(body)

    def routing(self, method="GET", body=None, *, preview=False):
        headers = {"Authorization": "Bearer " + self.token} if self.token else {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        request = urllib.request.Request(
            self.base + "/admin/routing" + ("/preview" if preview else ""),
            headers=headers,
            data=data,
            method=method,
        )
        with self.opener.open(request, timeout=10) as response:
            result = response.read(1_000_001)
        if len(result) > 1_000_000:
            raise ValueError("Routing response exceeded size limit")
        return json.loads(result)


class UpdateChannel:
    """The button's line to the host. The dashboard has no Docker or systemd access, so it drops
    `request` in a directory it shares with the host; the host's infra-localrouter-update.path starts
    bin/localrouter-update, which deploys the latest main and keeps `status.json` current there."""

    STATES = {"running", "done", "current", "failed"}
    LOG_LINES, STALE_SECS = 30, 35 * 60

    def __init__(self, directory):
        self.dir = Path(directory)
        self.request_file = self.dir / "request"

    def status(self):
        try:
            raw = json.loads((self.dir / "status.json").read_text())
            if not isinstance(raw, dict):
                raise ValueError
        except (OSError, ValueError):
            raw = {}
        state = raw.get("state") if raw.get("state") in self.STATES else "idle"
        if state == "running" and time.time() - float(raw.get("started_at") or 0) > self.STALE_SECS:
            state, raw["message"] = "failed", "The update stopped without reporting back."
        if state not in ("running",) and self.request_file.exists():
            state = "queued"

        def text(key, n):
            return str(raw.get(key) or "")[:n]

        return {
            "enabled": True,
            "now": time.time(),
            "state": state,
            "started_at": raw.get("started_at"),
            "finished_at": raw.get("finished_at"),
            "from": text("from", 12),
            "to": text("to", 12),
            "subject": text("subject", 200),
            "message": text("message", 300),
            "log": [str(line)[:300] for line in (raw.get("log") or [])[-self.LOG_LINES :]],
        }

    def request(self):
        """True if a request was queued; False if an update is already queued or running."""
        if self.status()["state"] in ("queued", "running"):
            return False
        try:
            fd = os.open(self.request_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w") as handle:
            json.dump({"at": time.time()}, handle)
        return True


def create_dashboard_app(
    *,
    team,
    audience,
    source_url="http://127.0.0.1:8787",
    token=None,
    validator=None,
    source=None,
    update_dir=None,
):
    validator = validator or AccessValidator(team, audience)
    source = source or StatsSource(source_url, token)
    updates = UpdateChannel(update_dir) if update_dir else None
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def boundary(request: Request, call_next):
        if request.url.path != "/healthz" and not await asyncio.to_thread(
            validator.check, request.headers.get("Cf-Access-Jwt-Assertion", "")
        ):
            return JSONResponse(
                {"error": "Sign in through Cloudflare Access to view this dashboard."}, 403
            )
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "same-origin",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": f"default-src 'self'; script-src 'self' {WIDGET}; "
                f"style-src 'self'; img-src 'self' data: blob:; connect-src 'self'; "
                f"frame-src {WIDGET}; font-src 'self'; "
                "object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            }
        )
        return response

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/")
    async def index():
        return FileResponse(WEB / "index.html", media_type="text/html")

    @app.get("/routing")
    async def routing_page():
        return FileResponse(WEB / "routing.html", media_type="text/html")

    @app.get("/assets/{asset:path}")
    async def asset(asset: str):
        if asset not in ASSETS:
            return JSONResponse({"error": "Not found"}, 404)
        return FileResponse(WEB / asset, media_type=ASSETS[asset])

    @app.get("/api/usage")
    async def usage(days: str = Query(default="7", pattern=r"^(1|7|30|90|365|all)$")):
        try:
            return await asyncio.to_thread(source.snapshot, days)
        except (OSError, ValueError, urllib.error.URLError):
            return JSONResponse(
                {"error": "Usage statistics are temporarily unavailable. Try refreshing."}, 503
            )

    @app.get("/api/update")
    async def update_status():
        if not updates:
            return {"enabled": False}
        return await asyncio.to_thread(updates.status)

    def dashboard_request(request):
        origin = request.headers.get("origin")
        return request.headers.get("x-localrouter-dashboard") == "routing" and (
            not origin or urlsplit(origin).netloc == request.headers.get("host")
        )

    async def routing_call(method="GET", body=None, *, preview=False):
        try:
            return await asyncio.to_thread(source.routing, method, body, preview=preview)
        except (OSError, ValueError, urllib.error.URLError):
            return JSONResponse({"error": "Routing settings are temporarily unavailable."}, 503)

    @app.get("/api/routing")
    async def routing_read():
        return await routing_call()

    @app.put("/api/routing")
    async def routing_save(body: RoutingPolicy, request: Request):
        if not dashboard_request(request):
            return JSONResponse({"error": "Refused: not a dashboard request."}, 403)
        return await routing_call("PUT", body.model_dump())

    @app.post("/api/routing/preview")
    async def routing_preview(body: PreviewRequest, request: Request):
        if not dashboard_request(request):
            return JSONResponse({"error": "Refused: not a dashboard request."}, 403)
        return await routing_call("POST", body.model_dump(), preview=True)

    @app.post("/api/update")
    async def update_start(request: Request):
        if not updates:
            return JSONResponse({"error": "Updating from the dashboard is not set up."}, 404)
        # The Access cookie rides along on cross-site requests, so insist on a header a page on
        # another origin cannot add without a CORS preflight (which this app never answers), and
        # on a same-origin Origin if the browser sends one.
        origin = request.headers.get("origin")
        if request.headers.get("x-localrouter-dashboard") != "update" or (
            origin and urlsplit(origin).netloc != request.headers.get("host")
        ):
            return JSONResponse({"error": "Refused: not a dashboard request."}, 403)
        if not await asyncio.to_thread(updates.request):
            return JSONResponse({"error": "An update is already in progress."}, 409)
        return JSONResponse(await asyncio.to_thread(updates.status), 202)

    return app
