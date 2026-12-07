import asyncio
import hashlib
import json
import logging
import math
import time
import uuid
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path

from . import structured
from .agy import AgyAdapter
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .errors import GatewayError
from .routing import Router
from .schemas import WEB_PROVIDERS

logger = logging.getLogger(__name__)


def usage_for_api(raw):
    # Claude separates ordinary input, cache reads, and cache creation.
    cached = raw.get("cache_read_input_tokens", 0)
    prompt = raw.get("input_tokens", 0) + cached + raw.get("cache_creation_input_tokens", 0)
    output = raw.get("output_tokens", 0)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "total_tokens": prompt + output,
        "prompt_tokens_details": {"cached_tokens": cached},
    }


PROVIDER_LABELS = {"claude": "Anthropic", "codex": "OpenAI", "agy": "Antigravity"}


@dataclass
class Job:
    id: str
    conversation: str
    model: str
    provider: str = "Anthropic"
    created: int = field(default_factory=lambda: int(time.time()))
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=32))
    task: asyncio.Task | None = None
    account: str | None = None
    reason: str | None = None
    project: str = "unknown"
    recorded: bool = False
    emitted: bool = False  # text already sent to the client, so no account fallback
    mode: str = "text"
    fallback_from: str | None = None
    ignored: list = field(default_factory=list)  # request parameters the CLI did not apply
    priority: bool = False

    async def next(self):
        item = await self.queue.get()
        if isinstance(item, GatewayError):
            raise item
        return item

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


class Service:
    def __init__(self, settings, store, adapter=None):
        self.settings = settings
        self.store = store
        self.router = Router(settings, store)
        # An injected adapter (tests) serves every provider.
        self.adapters = (
            dict.fromkeys(PROVIDER_LABELS, adapter)
            if adapter
            else {
                "claude": ClaudeAdapter(settings),
                "codex": CodexAdapter(settings),
                "agy": AgyAdapter(settings),
            }
        )
        self.semaphore = asyncio.Semaphore(settings.concurrency)
        self.pending = 0
        # project -> [semaphore, pending]; entries go away when an app has nothing pending.
        self.apps = {}
        self.busy = set()
        self.tasks = set()
        self.checks = {}  # account id -> when its last quota check was started
        self.router.on_stale_block = self.check_quota
        if any(a.enabled and a.provider == "agy" for a in settings.accounts):
            logger.warning(
                "agy is enabled (experimental). Antigravity's terms bar using its harness as a raw "
                "model proxy for an external inference backend; read the README's terms section."
            )

    async def start(self, request, cid=None, key=None, project=None):
        selected = (
            request.base_model()
            or (
                next((m.id for m in self.settings.models if m.provider == "codex"), None)
                if request.is_exec()
                else None
            )
            or self.settings.default_model
            or next((m.id for m in self.settings.models if m.provider == "claude"), None)
        )
        model = next((m for m in self.settings.models if m.id == selected), None)
        if not model:
            raise GatewayError("unknown_model", "Unknown model alias", 400)
        if request.is_exec() and model.provider != "codex":
            raise GatewayError(
                "unsupported_mode",
                f"Exec mode is not supported for provider '{model.provider}'",
                400,
            )
        if request.web_search() and model.provider not in WEB_PROVIDERS:
            raise GatewayError(
                "unsupported_parameter",
                f"Web search is not supported for provider '{model.provider}'",
                400,
            )
        ignored = request.ignored_parameters(model.provider)
        if ignored and request.provider and request.provider.require_parameters:
            raise GatewayError(
                "unsupported_parameter",
                f"CLI cannot honour requested parameters: {', '.join(ignored)}",
                400,
            )
        if request.is_exec() and request.cwd is not None:
            cwd_path = Path(request.cwd).expanduser().resolve()
            if not cwd_path.is_dir():
                raise GatewayError(
                    "invalid_cwd", f"Working directory does not exist: {request.cwd}", 400
                )
        if not any(a.enabled and a.provider == model.provider for a in self.settings.accounts):
            raise GatewayError(
                "provider_unavailable", f"No enabled account for provider {model.provider}", 503
            )
        project = project or "unknown"
        per_app = min(
            self.settings.app_concurrency or self.settings.concurrency, self.settings.concurrency
        )
        app = self.apps.get(project)
        if app and app[1] >= per_app + self.settings.max_queue:
            logger.warning("queue full: project=%s model=%s refused", project, model.id)
            raise GatewayError(
                "queue_full",
                f"Request queue is full for app '{project}' ({per_app} running and "
                f"{self.settings.max_queue} waiting)",
                503,
                retry_after=10,
            )
        if request.session_id and not cid:
            cid = "session-" + hashlib.sha256(request.session_id.encode()).hexdigest()
        if cid and not request.session_id and not self.store.conversation(cid):
            raise GatewayError("unknown_conversation", "Unknown conversation ID", 404)
        messages = [m.normalized() for m in request.messages]
        fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "model": model.id,
                    "messages": messages,
                    "conversation": cid,
                    "parameters": request.model_dump(
                        exclude={"messages", "stream", "stream_options", "priority"}
                    ),
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        rid = (
            ("req-" + hashlib.sha256(key.encode()).hexdigest())
            if key
            else "req-" + uuid.uuid4().hex
        )
        existing = self.store.request(rid)
        if existing:
            if existing["fingerprint"] != fingerprint:
                raise GatewayError(
                    "idempotency_conflict", "Idempotency key belongs to a different request", 409
                )
            if existing["state"] != "complete":
                raise GatewayError(
                    "request_interrupted",
                    "Prior request is running or interrupted; inspect history before retrying with a new key",
                    409,
                )
            result = json.loads(existing["response"])
            job = Job(rid, existing["conversation"], model.id, PROVIDER_LABELS[model.provider])
            job.created = result["created"]
            job.account = result["localrouter"]["account"]
            job.reason = "idempotent_replay"
            job.ignored = ignored
            job.queue.put_nowait(
                {"type": "text", "text": result["choices"][0]["message"]["content"]}
            )
            job.queue.put_nowait({"type": "done", "response": result})
            return job
        cid = cid or "chat-" + uuid.uuid4().hex
        if cid in self.busy or rid in self.busy:
            raise GatewayError(
                "conversation_busy", "Conversation or request already has an active turn", 409
            )
        previous = self.store.conversation(cid)
        if previous and previous["history"] != messages[:-1]:
            raise GatewayError(
                "history_conflict",
                "Supply the exact stored history followed by one new user turn; omit conversation ID to branch",
                409,
            )
        self.busy.update((cid, rid))
        self.pending += 1
        app = self.apps.setdefault(project, [asyncio.Semaphore(per_app), 0])
        app[1] += 1
        held = None
        try:
            # The app's own slot first, so its backlog waits there rather than in the global
            # queue ahead of other apps. One deadline covers both waits.
            async with asyncio.timeout(self.settings.queue_timeout):
                held = "app"
                await app[0].acquire()
                held = "global"
                await self.semaphore.acquire()
        except BaseException as exc:
            if held == "global":
                app[0].release()
            self.busy.difference_update((cid, rid))
            self._leave(project)
            if isinstance(exc, TimeoutError):
                logger.warning(
                    "queue timeout: project=%s model=%s waited %ss with %d requests pending",
                    project,
                    model.id,
                    self.settings.queue_timeout,
                    self.pending + 1,
                )
                busy = (
                    f"all {per_app} of this app's slots are busy"
                    if held == "app"
                    else f"all {self.settings.concurrency} are busy"
                )
                raise GatewayError(
                    "queue_timeout",
                    f"Timed out after {self.settings.queue_timeout:g}s waiting for an execution "
                    f"slot: {busy}",
                    503,
                    retry_after=10,
                ) from exc
            raise
        job = Job(rid, cid, model.id, PROVIDER_LABELS[model.provider])
        job.project = project
        job.priority = request.priority
        job.mode = "exec" if request.is_exec() else "text"
        job.ignored = ignored
        allow_fallbacks = request.provider is None or request.provider.allow_fallbacks
        task = asyncio.create_task(
            self._work(
                job,
                model,
                messages,
                previous,
                fingerprint,
                allow_fallbacks,
                request.output_spec(),
                options={
                    "exec_mode": request.is_exec(),
                    "cwd": request.cwd,
                    "effort": request.effort(),
                    "web": request.web_search(),
                },
                auto_fallback=request.allows_auto_fallback(),
            )
        )
        job.task = task
        self.tasks.add(task)

        task.add_done_callback(lambda completed: self._release(job, completed))
        return job

    def _release(self, job, completed):
        if completed not in self.tasks:
            return
        self.tasks.discard(completed)
        self.busy.difference_update((job.conversation, job.id))
        self.semaphore.release()
        self.apps[job.project][0].release()
        self._leave(job.project)

    def _leave(self, project):
        self.pending -= 1
        app = self.apps[project]
        app[1] -= 1
        if not app[1]:
            del self.apps[project]

    async def _turn(self, job, model, account, messages, session, spec, options):
        # A structured answer is held back until it has been validated.
        text = ""
        result = None
        async with aclosing(
            self.adapters[model.provider].run(
                account, model, messages, session, output=spec, **options
            )
        ) as events:
            async for event in events:
                if event["type"] == "text":
                    text += event["text"]
                    if len(text) > self.settings.max_output_chars:
                        raise GatewayError("output_too_large", "Response exceeded the output limit")
                    if event["text"] and not spec:
                        job.emitted = True
                        await job.queue.put(event)
                elif event["type"] == "result":
                    result = event
                elif event["type"] == "rate_limit":
                    self.observe_event(account.id, event["data"])
        if not result:
            raise GatewayError("missing_result", "Provider did not complete the turn")
        return text, result

    async def _conform(self, job, model, account, messages, spec, text, result, options):
        try:
            return structured.check(text, spec), result
        except structured.Invalid as exc:
            problem = exc
        # One correction turn, replayed statelessly so the stored session stays clean.
        retry = messages + [
            {"role": "assistant", "content": text},
            {"role": "user", "content": structured.repair_prompt(problem, spec)},
        ]
        # A repair is another provider turn and must respect newly observed reserve crossings.
        self.router.select(
            model,
            pinned=account.id,
            excluded=[a.id for a in self.settings.accounts if a.id != account.id],
            priority=job.priority,
        )
        text, second = await self._turn(job, model, account, retry, None, spec, options)
        usage = {
            k: result.get("usage", {}).get(k, 0) + second.get("usage", {}).get(k, 0)
            for k in {*result.get("usage", {}), *second.get("usage", {})}
        }
        result = {**second, "session": "", "usage": usage}
        try:
            return structured.check(text, spec), result
        except structured.Invalid as exc:
            raise GatewayError(
                "invalid_structured_output",
                f"The model's answer did not match the requested format after a retry: {exc}",
                502,
            ) from None

    async def _work(
        self,
        job,
        model,
        messages,
        previous,
        fingerprint,
        allow_fallbacks=True,
        spec=None,
        options=None,
        auto_fallback=False,
    ):
        options = {"exec_mode": False, "cwd": None, **(options or {})}
        exec_mode = options["exec_mode"]
        begun = False
        started = time.monotonic()
        try:
            # Includes queue backpressure from a slow client, so a disconnected or
            # stalled stream cannot retain a process and slot indefinitely.
            async with asyncio.timeout(self.settings.request_timeout):
                active_model = model
                fallback_from = None
                excluded = set()
                pinned = (
                    previous["account"]
                    if previous and previous["model"] == active_model.id
                    else None
                )
                max_attempts = len(self.settings.accounts) * 2 + 1
                for _ in range(max_attempts):
                    account = None
                    reason = None
                    try:
                        account, reason = self.router.select(
                            active_model, pinned, excluded, priority=job.priority
                        )
                    except GatewayError as exc:
                        if exc.code in {"accounts_unavailable", "quota_reserved", "quota_unknown"}:
                            if (
                                active_model.provider == "claude"
                                and allow_fallbacks
                                and auto_fallback
                                and not job.emitted
                                and not fallback_from
                            ):
                                codex_model = next(
                                    (
                                        m
                                        for m in self.settings.models
                                        if m.provider == "codex"
                                        and any(
                                            a.enabled and a.provider == "codex"
                                            for a in self.settings.accounts
                                        )
                                    ),
                                    None,
                                )
                                if codex_model:
                                    logger.warning(
                                        "request %s: falling back from %s to %s: %s",
                                        job.id,
                                        active_model.id,
                                        codex_model.id,
                                        exc.message,
                                    )
                                    fallback_from = active_model.id
                                    active_model = codex_model
                                    excluded = set()
                                    pinned = None
                                    job.provider = PROVIDER_LABELS[active_model.provider]
                                    continue
                        raise

                    job.account, job.reason = account.id, reason
                    session = (
                        previous["session"]
                        if (
                            previous
                            and not previous["dirty"]
                            and previous["account"] == account.id
                            and previous["model"] == active_model.id
                        )
                        else None
                    )
                    if not begun:
                        self.store.begin(
                            job.id,
                            job.conversation,
                            fingerprint,
                            active_model.id,
                            account.id,
                            messages[:-1],
                        )
                        begun = True
                    self.store.touch(account.id)
                    try:
                        text, result = await self._turn(
                            job,
                            active_model,
                            account,
                            messages,
                            session,
                            spec,
                            options,
                        )
                        if spec:
                            text, result = await self._conform(
                                job,
                                active_model,
                                account,
                                messages,
                                spec,
                                text,
                                result,
                                options,
                            )
                            await job.queue.put({"type": "text", "text": text})
                    except GatewayError as exc:
                        # Only failures that say the account itself is unusable cool it down.
                        retryable = exc.cooldown > 0
                        if retryable:
                            self.router.cool(account.id, exc.code, exc.message, exc.cooldown)
                        if retryable and not job.emitted and allow_fallbacks:
                            logger.info(
                                "request %s: retrying without %s after %s",
                                job.id,
                                account.id,
                                exc.code,
                            )
                            excluded.add(account.id)
                            pinned = None
                            continue
                        raise
                    native_finish = result.get("native_finish_reason", "end_turn")
                    finish = {"max_tokens": "length", "refusal": "content_filter"}.get(
                        native_finish, "stop"
                    )
                    routing_reason = reason
                    if fallback_from:
                        routing_reason = f"fallback_claude_exhausted_{reason}"
                    localrouter_meta = {
                        "conversation_id": job.conversation,
                        "account": account.id,
                        "routing_reason": routing_reason,
                        "cache_creation_input_tokens": result.get("usage", {}).get(
                            "cache_creation_input_tokens", 0
                        ),
                        "mode": "exec" if exec_mode else "text",
                    }
                    if fallback_from:
                        localrouter_meta["fallback_from"] = fallback_from
                    response = {
                        "id": job.id,
                        "object": "chat.completion",
                        "created": job.created,
                        "model": active_model.id,
                        "provider": job.provider,
                        "choices": [
                            {
                                "index": 0,
                                "message": {
                                    "role": "assistant",
                                    "content": text,
                                    "refusal": None,
                                    "reasoning": None,
                                },
                                "finish_reason": finish,
                                "native_finish_reason": native_finish,
                                "logprobs": None,
                            }
                        ],
                        "usage": usage_for_api(result.get("usage", {})),
                        "localrouter": localrouter_meta,
                    }
                    history = messages + [{"role": "assistant", "content": text}]
                    job.model = active_model.id
                    job.account = account.id
                    job.reason = routing_reason
                    job.mode = "exec" if exec_mode else "text"
                    job.fallback_from = fallback_from
                    self.store.complete(
                        job.id,
                        job.conversation,
                        active_model.id,
                        account.id,
                        result["session"],
                        history,
                        response,
                    )
                    self.record(job, result.get("usage"), False, started)
                    logger.info(
                        "request %s ok: project=%s model=%s account=%s reason=%s %.1fs",
                        job.id,
                        job.project,
                        active_model.id,
                        account.id,
                        routing_reason,
                        time.monotonic() - started,
                    )
                    await job.queue.put({"type": "done", "response": response})
                    return
                raise GatewayError(
                    "accounts_unavailable",
                    "All eligible accounts failed before producing a response",
                    503,
                )
        except asyncio.CancelledError:
            if begun:
                self.store.fail(job.id)
                self.record(job, None, True, started)
            raise
        except Exception as exc:
            if begun:
                self.store.fail(job.id)
            self.record(job, None, True, started)
            if isinstance(exc, TimeoutError):
                exc = GatewayError(
                    "request_timeout", "Request exceeded its execution deadline", 504
                )
            elif not isinstance(exc, GatewayError):
                logger.exception("request %s failed internally", job.id)
                exc = GatewayError("internal_error", "Request failed internally", 500)
            logger.warning(
                "request %s failed: project=%s model=%s account=%s %s (%d) after %.1fs: %s",
                job.id,
                job.project,
                job.model,
                job.account or "-",
                exc.code,
                exc.status,
                time.monotonic() - started,
                exc.message,
            )
            # Never block cleanup behind a full output queue.
            while job.queue.full():
                job.queue.get_nowait()
            job.queue.put_nowait(exc)
        finally:
            self._release(job, asyncio.current_task())

    def record(self, job, usage, error, started):
        # Once per job, and telemetry must never fail a request.
        if job.recorded:
            return
        job.recorded = True
        try:
            self.store.usage.record(
                job.project, job.model, job.account, usage, error, time.monotonic() - started
            )
        except Exception:
            logger.exception("Failed to record usage")

    def observe_event(self, account, data):
        # Verified against Claude Code 2.1.318: unifiedWindows supplies both
        # windows, including utilization above 1.0 when a limit is exceeded.
        windows = data.get("unifiedWindows", {})
        if not isinstance(windows, dict):
            return
        if not windows and data.get("rateLimitType"):
            windows = {data["rateLimitType"]: data}
        for window, observation in windows.items():
            if window not in ("five_hour", "seven_day") or not isinstance(observation, dict):
                continue
            resets = observation.get("resetsAt")
            if (
                not isinstance(resets, (int, float))
                or not math.isfinite(resets)
                or resets <= time.time()
            ):
                continue
            utilization = observation.get("utilization")
            if (
                isinstance(utilization, (int, float))
                and math.isfinite(utilization)
                and utilization >= 0
            ):
                used = min(100, utilization * 100)
            elif observation.get("status") == "rejected":
                used = 100
            else:
                continue
            self.store.observe(account, window, used, resets, "claude_rate_limit_event")

    def check_quota(self, account_ids):
        """Refresh old blocking readings with a minimal request of our own, never a caller's."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        now = time.time()
        for account_id in account_ids:
            if now - self.checks.get(account_id, 0) < self.settings.quota_recheck_after:
                continue
            account = next((a for a in self.settings.accounts if a.id == account_id), None)
            models = [m for m in self.settings.models if account and m.provider == account.provider]
            if not models:
                continue
            # The cheapest model the provider offers, when it is recognisable.
            model = next((m for m in models if "haiku" in f"{m.id} {m.cli_model}"), models[0])
            self.checks[account_id] = now
            task = loop.create_task(self._check_quota(account, model))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)

    async def _check_quota(self, account, model):
        started = time.monotonic()
        usage, error = None, False
        try:
            async with self.semaphore, asyncio.timeout(self.settings.request_timeout):
                async with aclosing(
                    self.adapters[model.provider].run(
                        account, model, [{"role": "user", "content": "Reply with OK."}], None
                    )
                ) as events:
                    async for event in events:
                        if event["type"] == "rate_limit":
                            self.observe_event(account.id, event["data"])
                        elif event["type"] == "result":
                            usage = event.get("usage")
            logger.info("quota check on %s with %s done", account.id, model.id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = True
            if isinstance(exc, GatewayError) and exc.cooldown > 0:
                self.router.cool(account.id, exc.code, exc.message, exc.cooldown)
            logger.warning("quota check on %s failed: %s", account.id, exc)
        finally:
            try:
                self.store.usage.record(
                    "localrouter-quota-check",
                    model.id,
                    account.id,
                    usage,
                    error,
                    time.monotonic() - started,
                )
            except Exception:
                logger.exception("Failed to record usage")

    async def close(self):
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
