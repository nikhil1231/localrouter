"""Read-only web origin, separate from the private inference/control API."""

import asyncio
import json
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import jwt
from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse

WEB = Path(__file__).with_name("web")
WIDGET = "https://widgets.example.com"   # the Widget button (script) and its panel (frame)
ASSETS = {
    "app.js": "application/javascript",
    "data.mjs": "application/javascript",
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


def create_dashboard_app(
    *, team, audience, source_url="http://127.0.0.1:8787", token=None, validator=None, source=None
):
    validator = validator or AccessValidator(team, audience)
    source = source or StatsSource(source_url, token)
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

    return app
