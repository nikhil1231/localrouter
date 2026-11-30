"""Control plane for caller-owned CLI processes. No prompts or credentials cross it."""

import time
import uuid
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import Field, StrictBool

from .config import Model, StrictModel
from .errors import GatewayError
from .telemetry import clean_label


class Start(StrictModel):
    provider: Literal["claude", "codex"] = "claude"
    priority: StrictBool = False
    id: uuid.UUID
    project: str = Field(min_length=1, max_length=200)
    model: str | None = Field(default=None, max_length=200)
    session: uuid.UUID | None = None
    resume: uuid.UUID | None = None
    resume_account: str | None = Field(default=None, max_length=64)
    migrate: bool = False
    excluded: list[str] = Field(default_factory=list, max_length=32)


class Tokens(StrictModel):
    input_tokens: int = Field(default=0, ge=0, le=10**12)
    cache_read_input_tokens: int = Field(default=0, ge=0, le=10**12)
    cache_creation_input_tokens: int = Field(default=0, ge=0, le=10**12)
    output_tokens: int = Field(default=0, ge=0, le=10**12)


class Result(StrictModel):
    sequence: int = Field(ge=1)
    usage: Tokens = Field(default_factory=Tokens)
    model: str | None = Field(default=None, max_length=200)
    session: uuid.UUID | None = None
    error: bool = False
    failure: Literal["rate_limit", "authentication_failed", "billing_error"] | None = None
    duration: float = Field(default=0, ge=0, le=86400, allow_inf_nan=False)


class Quota(StrictModel):
    # Only rate_limit_info, never the surrounding CLI event or message text.
    unifiedWindows: dict = Field(default_factory=dict)
    rateLimitType: str | None = None
    utilization: float | None = Field(default=None, allow_inf_nan=False)
    resetsAt: float | None = Field(default=None, allow_inf_nan=False)
    status: str | None = None


class Close(StrictModel):
    error: bool = False
    duration: float = Field(default=0, ge=0, le=86400, allow_inf_nan=False)


def model_id(settings, name, provider="claude"):
    match = next(
        (
            m
            for m in settings.models
            if m.provider == provider
            and (
                name in (m.id, m.cli_model, m.id.removeprefix(provider + "/"))
                or (name is None and provider == "codex")
            )
        ),
        None,
    )
    return match.id if match else provider + "/" + (clean_label(name, 180) or "default")


def bind(db, session, account):
    if not session:
        return
    row = db.execute("SELECT account FROM cli_sessions WHERE id=?", (str(session),)).fetchone()
    if row and row["account"] != account:
        raise GatewayError("session_conflict", "Session belongs to another account", 409)
    db.execute("INSERT OR IGNORE INTO cli_sessions VALUES (?,?)", (str(session), account))


router = APIRouter(prefix="/cli")


@router.get("/accounts")
async def profiles(request: Request, provider: Literal["claude", "codex"] = "claude"):
    return {
        "accounts": [
            {"id": a.id, "enabled": a.enabled, "config_dir": str(a.cli_config_dir or a.config_dir)}
            for a in request.app.state.service.settings.accounts
            if a.provider == provider
        ]
    }


@router.post("/runs")
async def start(body: Start, request: Request):
    service = request.app.state.service
    db = service.store.db
    rid = str(body.id)
    existing = db.execute("SELECT * FROM cli_runs WHERE id=?", (rid,)).fetchone()
    if existing:
        raise GatewayError("run_exists", "Use a new run ID for each CLI process", 409)
    pinned = None
    if body.resume:
        row = db.execute(
            "SELECT account FROM cli_sessions WHERE id=?", (str(body.resume),)
        ).fetchone()
        pinned = row["account"] if row else body.resume_account
        if not pinned:
            raise GatewayError(
                "session_unknown", "Cannot locate the resumed session's account", 409
            )
    model = Model(
        id=model_id(service.settings, body.model, body.provider),
        provider=body.provider,
        cli_model="unused",
    )
    if pinned and not any(
        a.id == pinned and a.provider == body.provider for a in service.settings.accounts
    ):
        raise GatewayError("session_conflict", "Session belongs to another provider", 409)
    account, reason = service.router.select(
        model, pinned=pinned, excluded=body.excluded, priority=body.priority
    )
    migrated_from = None
    if pinned and account.id != pinned:
        if not (body.migrate and body.resume):
            raise GatewayError(
                "session_account_unavailable", "The session's account is unavailable", 503
            )
        # The caller can copy the transcript across, so the conversation moves to a free account.
        migrated_from = pinned
        db.execute(
            "INSERT INTO cli_sessions VALUES (?,?) ON CONFLICT(id) DO UPDATE SET account=excluded.account",
            (str(body.resume), account.id),
        )
    with db:
        bind(db, body.resume, account.id)
        bind(db, body.session, account.id)
        db.execute(
            "INSERT INTO cli_runs (id,project,model,account,created) VALUES (?,?,?,?,?)",
            (rid, clean_label(body.project), model.id, account.id, time.time()),
        )
    service.store.touch(account.id)
    return {
        "id": rid,
        "account": account.id,
        "reason": reason,
        "migrated_from": migrated_from,
        "config_dir": str(account.cli_config_dir or account.config_dir),
    }


def run(service, rid):
    row = service.store.db.execute("SELECT * FROM cli_runs WHERE id=?", (str(rid),)).fetchone()
    if not row:
        raise GatewayError("unknown_run", "Unknown CLI run", 404)
    return row


@router.post("/runs/{rid}/result")
async def result(rid: uuid.UUID, body: Result, request: Request):
    service = request.app.state.service
    row = run(service, rid)
    if body.sequence <= row["sequence"]:
        return {"status": "already_recorded"}
    if row["closed"] or body.sequence != row["sequence"] + 1:
        raise GatewayError("report_conflict", "CLI results must arrive in order before close", 409)
    provider = next(a.provider for a in service.settings.accounts if a.id == row["account"])
    model = model_id(service.settings, body.model, provider) if body.model else row["model"]
    with service.store.db as db:
        bind(db, body.session, row["account"])
        db.execute(
            "UPDATE cli_runs SET sequence=?,model=? WHERE id=?", (body.sequence, model, str(rid))
        )
        # UsageLedger commits the sequence and counters together. A retried report cannot bill twice.
        service.store.usage.record(
            row["project"],
            model,
            row["account"],
            body.usage.model_dump(),
            body.error,
            body.duration,
        )
    if body.failure:
        service.router.cool(row["account"], body.failure, f"reported by a host {provider} run", 60)
    else:
        service.store.touch(row["account"])
    return {"status": "recorded"}


@router.post("/runs/{rid}/quota")
async def quota(rid: uuid.UUID, body: Quota, request: Request):
    service = request.app.state.service
    row = run(service, rid)
    service.observe_event(row["account"], body.model_dump(exclude_none=True))
    return {"status": "recorded"}


@router.post("/runs/{rid}/close")
async def close(rid: uuid.UUID, body: Close, request: Request):
    service = request.app.state.service
    row = run(service, rid)
    if not row["closed"]:
        with service.store.db as db:
            db.execute("UPDATE cli_runs SET closed=1 WHERE id=?", (str(rid),))
            if body.error and not row["sequence"]:
                service.store.usage.record(
                    row["project"], row["model"], row["account"], error=True, duration=body.duration
                )
    return {"status": "closed"}
