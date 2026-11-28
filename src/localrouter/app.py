import asyncio
import fcntl
import hmac
import json
import os
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException

from .access import LocalAccess
from .catalog import ModelCatalog
from .cli_routes import router as cli_router
from .errors import GatewayError
from .routing_routes import router as routing_router
from .schemas import EFFORT_PROVIDERS, WEB_PROVIDERS, ChatRequest, QuotaObservation
from .service import Job, Service
from .store import Store
from .telemetry import DIMENSIONS, ProjectResolver, table


class BodyLimit:
    def __init__(self, app, limit):
        self.app, self.limit = app, limit

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        # Buffer a strictly bounded request before handing it to JSON parsing.
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            size += len(message.get("body", b""))
            if size > self.limit:
                response = JSONResponse(
                    GatewayError("body_too_large", "Request body is too large", 413).payload(),
                    status_code=413,
                )
                return await response(scope, receive, send)
            chunks.append(message)
            if not message.get("more_body"):
                break

        async def replay():
            return chunks.pop(0) if chunks else await receive()

        await self.app(scope, replay, send)


async def while_connected(request, awaitable):
    task = asyncio.ensure_future(awaitable)

    async def disconnected():
        while not await request.is_disconnected():
            await asyncio.sleep(0.1)

    watcher = asyncio.create_task(disconnected())
    handed_off = False
    try:
        done, _ = await asyncio.wait((task, watcher), return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            result = task.result()
            handed_off = True
            return result
        raise GatewayError("client_disconnected", "Client disconnected", 499)
    finally:
        for pending in (task, watcher):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(task, watcher, return_exceptions=True)
        if not handed_off and not task.cancelled() and task.exception() is None:
            result = task.result()
            if isinstance(result, Job):
                await result.close()


FALLBACK_GUIDE = """# LocalRouter

An OpenRouter-compatible text chat completions API backed by local CLI subscriptions.
Point an OpenAI/OpenRouter client at `/api/v1` on this host. Text in and out, plus structured
output (`response_format` json_object or json_schema, validated before it is returned). No tools or
images. No API key is needed in local mode.
"""


def render_guide(settings):
    try:
        text = settings.guide_file.read_text() if settings.guide_file else FALLBACK_GUIDE
    except OSError:
        text = FALLBACK_GUIDE
    enabled = {a.provider: [] for a in settings.accounts if a.enabled}
    for account in settings.accounts:
        if account.enabled:
            enabled[account.provider].append(account.id)
    lines = [
        "",
        "## Live configuration",
        "",
        "Enabled accounts: "
        + (", ".join(f"{p} ({', '.join(ids)})" for p, ids in enabled.items()) or "none"),
        "",
        "Models:",
        "",
    ]
    lines += [f"- `{m.id}`" for m in settings.models if m.provider in enabled]
    return text.rstrip() + "\n" + "\n".join(lines) + "\n"


# Only what is honoured. Sampling controls are accepted but ignored, so are not listed.
SUPPORTED_PARAMETERS = ["response_format", "structured_outputs"]


def supported_parameters(provider):
    extra = ["reasoning", "reasoning_effort"] if provider in EFFORT_PROVIDERS else []
    return SUPPORTED_PARAMETERS + extra


def model_description(provider):
    text = (
        "Local CLI subscription adapter: text, plus structured output via "
        "response_format (json_object, json_schema)"
    )
    if provider in EFFORT_PROVIDERS:
        text += "; reasoning effort"
    if provider in WEB_PROVIDERS:
        text += "; web search via plugins [{id: web}] or the :online suffix"
    return text


TOKENIZERS = {"claude": "Claude", "codex": "GPT", "agy": "Other"}


def create_app(settings, token=None, adapter=None):
    if settings.auth_mode == "token" and (token is None or len(token) < 24):
        raise ValueError("Local access token must contain at least 24 characters")

    @asynccontextmanager
    async def lifespan(app):
        settings.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(settings.state_dir, 0o700)
        lock = (settings.state_dir / "server.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            raise RuntimeError("Another LocalRouter server is using this state directory") from None
        store = Store(
            os.environ["DATABASE_URL"],
            settings.usage_hourly_days,
            settings.usage_retention_days,
        )
        service = Service(settings, store, adapter)
        app.state.service = service
        catalog_task = None
        try:
            if settings.discover_models:
                catalog = ModelCatalog(settings)
                await catalog.refresh()
                catalog_task = asyncio.create_task(catalog.run())
            yield
        finally:
            if catalog_task:
                catalog_task.cancel()
                await asyncio.gather(catalog_task, return_exceptions=True)
            await service.close()
            store.close()
            lock.close()

    app = FastAPI(
        title="LocalRouter",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(BodyLimit, limit=settings.max_body_bytes)
    resolver = ProjectResolver()
    if settings.auth_mode == "local":
        app.add_middleware(LocalAccess, networks=settings.trusted_networks)

    async def authorize(authorization: str | None = Header(default=None)):
        if settings.auth_mode == "local":
            return
        supplied = (authorization or "").removeprefix("Bearer ")
        if (
            not authorization
            or not authorization.startswith("Bearer ")
            or not hmac.compare_digest(supplied.encode(), token.encode())
        ):
            raise GatewayError("unauthorized", "A valid local bearer token is required", 401)

    @app.exception_handler(GatewayError)
    async def gateway_error(request, exc):
        return JSONResponse(exc.payload(), status_code=exc.status, headers=exc.headers())

    @app.exception_handler(HTTPException)
    async def http_error(request, exc):
        return JSONResponse(
            GatewayError("http_error", str(exc.detail), exc.status_code).payload(),
            status_code=exc.status_code,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Pydantic's default detail includes user input; return field names only. The
        # request-level checks in schemas.py raise fixed messages, so those are passed on.
        fields = [".".join(str(x) for x in e["loc"]) for e in exc.errors()]
        reasons = [
            e["msg"].removeprefix("Value error, ")
            for e in exc.errors()
            if e["type"] == "value_error" and tuple(e["loc"]) == ("body",)
        ]
        return JSONResponse(
            GatewayError(
                "invalid_request",
                "; ".join(reasons) or "Invalid or unsupported request fields: " + ", ".join(fields),
                400,
            ).payload(),
            status_code=400,
        )

    @app.get("/", dependencies=[Depends(authorize)])
    @app.get("/llms.txt", dependencies=[Depends(authorize)])
    async def guide():
        return PlainTextResponse(render_guide(settings), media_type="text/markdown; charset=utf-8")

    @app.get("/healthz")
    async def health():
        return {"status": "ok"}

    @app.get("/readyz", dependencies=[Depends(authorize)])
    async def ready():
        enabled = [a for a in settings.accounts if a.enabled]
        return JSONResponse(
            {
                "status": "configured" if enabled else "unavailable",
                "authentication": "checked_on_request",
                "accounts": len(enabled),
            },
            status_code=200 if enabled else 503,
        )

    @app.get("/api/v1/models", dependencies=[Depends(authorize)])
    @app.get("/v1/models", dependencies=[Depends(authorize)])
    async def models():
        providers = {a.provider for a in settings.accounts if a.enabled}
        return {
            "object": "list",
            "data": [
                {
                    "id": m.id,
                    "object": "model",
                    "created": 0,
                    "owned_by": m.provider,
                    "name": m.id,
                    "canonical_slug": m.id,
                    "hugging_face_id": None,
                    "context_length": m.context_length,
                    "top_provider": {
                        "context_length": m.context_length,
                        "max_completion_tokens": None,
                        "is_moderated": True,
                    },
                    "per_request_limits": None,
                    "default_parameters": {},
                    "description": model_description(m.provider),
                    "supported_parameters": supported_parameters(m.provider),
                    "pricing": {"prompt": "0", "completion": "0"},
                    "architecture": {
                        "modality": "text->text",
                        "input_modalities": ["text"],
                        "output_modalities": ["text"],
                        "tokenizer": TOKENIZERS[m.provider],
                        "instruct_type": None,
                    },
                }
                for m in settings.models
                if m.provider in providers
            ],
        }

    @app.get("/admin/accounts", dependencies=[Depends(authorize)])
    async def accounts():
        service = app.state.service
        now = time.time()
        return {
            "accounts": [
                {
                    "id": a.id,
                    "provider": a.provider,
                    "enabled": a.enabled,
                    "implemented": True,
                    "quota": [
                        {
                            **q,
                            "fresh": q["resets"] > now
                            and now - q["observed"] <= settings.quota_max_age,
                        }
                        for q in service.store.quotas(a.id)
                    ],
                    "state": service.store.account_state(a.id),
                }
                for a in settings.accounts
            ]
        }

    @app.put("/admin/accounts/{account_id}/quota", dependencies=[Depends(authorize)])
    async def quota(account_id: str, body: QuotaObservation):
        if not any(a.id == account_id for a in settings.accounts):
            raise GatewayError("unknown_account", "Unknown account", 404)
        if body.resets_at <= time.time():
            raise GatewayError("invalid_reset", "Reset time must be in the future", 400)
        app.state.service.store.observe(
            account_id, body.window, body.used_percentage, body.resets_at, "manual"
        )
        return {"status": "recorded", "source": "manual"}

    @app.get("/admin/dashboard", dependencies=[Depends(authorize)])
    async def dashboard(days: str = Query(default="7", pattern=r"^(1|7|30|90|365|all)$")):
        now = time.time()
        duration = int(days) if days != "all" else 36500
        granularity = "hour" if duration == 1 else "day"
        bucket = 3600 if granularity == "hour" else 86400
        # Include complete UTC buckets, including the current partial bucket.
        count = 24 if granularity == "hour" else duration
        since = int(now // bucket * bucket) - (count - 1) * bucket
        service = app.state.service
        rows = service.store.usage.query(since, ("project", "model", "account"), granularity)
        return {
            "generated_at": int(now),
            "since": since,
            "granularity": granularity,
            "rows": rows,
            "accounts": (await accounts())["accounts"],
            "hourly_days": settings.usage_hourly_days,
            "retention_days": settings.usage_retention_days,
            "quota_max_age": settings.quota_max_age,
        }

    @app.get("/admin/usage", dependencies=[Depends(authorize)])
    async def usage(
        days: float = 7,
        by: str = "project",
        granularity: str | None = None,
        project: str | None = None,
        format: str = "json",
    ):
        keys = [k for k in by.split(",") if k]
        if any(k not in DIMENSIONS for k in keys) or granularity not in (None, "hour", "day"):
            raise GatewayError(
                "invalid_request",
                "by takes project,model,account; granularity takes hour or day",
                400,
            )
        since = time.time() - max(0.0, days) * 86400
        rows = app.state.service.store.usage.query(since, keys, granularity, project)
        if format == "table":
            columns = (["period"] if granularity else []) + [d for d in DIMENSIONS if d in keys]
            return PlainTextResponse(table(rows, columns))
        return {"since": int(since), "by": keys, "granularity": granularity, "rows": rows}

    @app.get("/admin/conversations/{cid}", dependencies=[Depends(authorize)])
    async def conversation(cid: str):
        result = app.state.service.store.conversation(cid)
        if not result:
            raise GatewayError("unknown_conversation", "Unknown conversation", 404)
        # Explicit authenticated access to canonical history for recovery.
        return result

    @app.post("/api/v1/chat/completions", dependencies=[Depends(authorize)])
    @app.post("/v1/chat/completions", dependencies=[Depends(authorize)])
    async def chat(
        body: ChatRequest,
        request: Request,
        x_conversation_id: str | None = Header(default=None, max_length=100),
        idempotency_key: str | None = Header(default=None, min_length=1, max_length=200),
        x_localrouter_project: str | None = Header(default=None, max_length=200),
        x_title: str | None = Header(default=None, max_length=200),
    ):
        service = app.state.service
        project = await resolver.resolve(
            request.client.host if request.client else None, x_localrouter_project, x_title
        )
        job = await while_connected(
            request, service.start(body, x_conversation_id, idempotency_key, project)
        )
        try:
            first = await while_connected(request, job.next())
            headers = {
                "X-Conversation-ID": job.conversation,
                "X-Request-ID": job.id,
                "X-Account-ID": job.account or "",
                "X-Routing-Reason": job.reason or "",
                "X-LocalRouter-Mode": job.mode,
            }
            if job.fallback_from:
                headers["X-Fallback-From"] = job.fallback_from
            if job.ignored:
                headers["X-LocalRouter-Ignored-Parameters"] = ",".join(job.ignored)
            if not body.stream:
                event = first
                while event["type"] != "done":
                    event = await while_connected(request, job.next())
                await job.close()
                headers["X-Account-ID"] = job.account or ""
                headers["X-Routing-Reason"] = job.reason or ""
                headers["X-LocalRouter-Mode"] = job.mode
                if job.fallback_from:
                    headers["X-Fallback-From"] = job.fallback_from
                return JSONResponse(
                    {k: v for k, v in event["response"].items() if k != "localrouter"},
                    headers=headers,
                )
        except BaseException:
            await job.close()
            raise

        async def stream():
            def chunk(delta, finish=None, usage=None, error=None, native=None):
                choice = {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": finish,
                    "native_finish_reason": native if native is not None else finish,
                    "logprobs": None,
                }
                value = {
                    "id": job.id,
                    "object": "chat.completion.chunk",
                    "created": job.created,
                    "model": job.model,
                    "provider": job.provider,
                    "choices": [choice],
                }
                if usage is not None:
                    value["usage"] = usage
                if error is not None:
                    value.update(error.payload())
                return "data: " + json.dumps(value) + "\n\n"

            try:
                yield chunk({"role": "assistant", "content": ""})
                event = first
                while True:
                    if event["type"] == "done":
                        terminal = {"role": "assistant", "content": ""}
                        final_choice = event["response"]["choices"][0]
                        finish = final_choice["finish_reason"]
                        native = final_choice.get("native_finish_reason", "end_turn")
                        yield chunk(terminal, finish, native=native)
                        # OpenRouter always emits a usage chunk, retaining choices[0].
                        yield chunk(
                            terminal, finish, usage=event["response"]["usage"], native=native
                        )
                        yield "data: [DONE]\n\n"
                        break
                    yield chunk({"content": event["text"]})
                    event = await while_connected(request, job.next())
            except GatewayError as exc:
                yield chunk({"content": ""}, "error", error=exc)
                yield "data: [DONE]\n\n"
            finally:
                await job.close()

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={**headers, "Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            background=BackgroundTask(job.close),
        )

    app.include_router(cli_router, dependencies=[Depends(authorize)])
    app.include_router(routing_router, dependencies=[Depends(authorize)])
    return app
