import logging
import time
from datetime import UTC, datetime

from .errors import GatewayError, needs_login

logger = logging.getLogger(__name__)
WINDOWS = {"five_hour", "seven_day"}


def clock(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d %H:%M UTC")


def relogin_hint(account):
    if account.provider == "claude":
        directory = account.cli_config_dir or account.config_dir
        return f"CLAUDE_CONFIG_DIR={directory} claude auth login --claudeai"
    if account.provider == "codex":
        return "codex login"
    return None


class Router:
    def __init__(self, settings, store):
        self.settings = settings
        self.store = store
        # Explanations only; persisted cooldowns decide availability.
        self.failures = {}
        # Called with the ids of accounts refused on an old blocking reading (set by Service).
        self.on_stale_block = None

    @property
    def policy(self):
        return self.store.routing_policy(self.settings.routing)

    def cool(self, account_id, code, message, seconds):
        until = time.time() + seconds
        self.store.touch(account_id, until)
        self.failures[account_id] = {"code": code, "message": message, "at": time.time()}
        logger.warning(
            "account %s cooling down for %ds after %s: %s", account_id, seconds, code, message
        )
        return until

    def _evaluate(self, model, policy, now, excluded):
        rows = []
        for account in self.settings.accounts:
            if account.provider != model.provider:
                continue
            if model.accounts is not None and account.id not in model.accounts:
                continue
            state = self.store.account_state(account.id)
            observations = [q for q in self.store.quotas(account.id) if q["resets"] > now]
            fresh = {
                q["window"]: q["used"]
                for q in observations
                if now - q["observed"] <= self.settings.quota_max_age
            }
            complete = fresh.keys() >= WINDOWS
            reserved = [
                q
                for q in observations
                if policy.reserve_enabled
                and q["used"] >= 100 - getattr(policy, q["window"] + "_reserve")
            ]
            exhausted = [q for q in observations if q["used"] >= 100]
            status, detail, wait = "available", "Available", None
            failure = self.failures.get(account.id)
            last = f"{failure['code']}: {failure['message']}" if failure else None
            login = bool(failure and needs_login(failure["code"], failure["message"]))
            if not account.enabled:
                status, detail = "disabled", "disabled in config"
            elif account.id in excluded:
                status, detail = "excluded", f"failed on this request ({last or 'see logs'})"
            elif state["cooldown"] > now:
                wait = state["cooldown"] - now
                status, detail = (
                    "cooldown",
                    f"cooling down for {wait:.0f}s after {last or 'a failure'}",
                )
            elif exhausted:
                wait = max(q["resets"] - now for q in exhausted)
                q = max(exhausted, key=lambda q: q["resets"])
                status = "exhausted"
                detail = f"{q['window']} quota at {q['used']:.0f}% until {clock(q['resets'])}"
            elif reserved:
                wait = max(q["resets"] - now for q in reserved)
                status = "reserved"
                detail = "Remaining allowance reserved for priority requests: " + "; ".join(
                    f"{q['window']} at {q['used']:g}% until {clock(q['resets'])}" for q in reserved
                )
            elif not complete:
                status, detail = "unknown", "Missing or stale quota observations"
            login = login and status in {"excluded", "cooldown"}
            if login:
                hint = relogin_hint(account)
                detail = f"LOGIN REQUIRED, {failure['message']}" + (
                    f". Log in again with: {hint}" if hint else ""
                )
            blockers = {"exhausted": exhausted, "reserved": reserved}.get(status, [])
            stale = bool(blockers) and (
                now - max(q["observed"] for q in blockers) > self.settings.quota_recheck_after
            )
            pressure = None
            if complete:
                short, weekly = fresh["five_hour"], fresh["seven_day"]
                if policy.mode == "balanced":
                    pressure = max(short, weekly)
                elif policy.mode == "five_hour":
                    pressure = short
                elif policy.mode == "weekly":
                    pressure = weekly
                elif policy.mode == "custom":
                    pressure = (
                        policy.five_hour_weight * short + (1 - policy.five_hour_weight) * weekly
                    )
            priority_ok = status in {"available", "reserved", "unknown"}
            normal_ok = (
                priority_ok
                and status != "reserved"
                and (complete or policy.unknown_quota == "allow")
            )
            rows.append(
                {
                    "id": account.id,
                    "login_required": login,
                    "status": status,
                    "detail": detail,
                    "retry_after": wait,
                    "normal_retry_after": (
                        max(q["resets"] - now for q in exhausted + reserved)
                        if status in {"exhausted", "reserved"}
                        else wait
                    ),
                    "quota": [
                        {**q, "fresh": now - q["observed"] <= self.settings.quota_max_age}
                        for q in observations
                    ],
                    "complete": complete,
                    "normal": normal_ok,
                    "priority": priority_ok,
                    "score": pressure,
                    "stale_block": stale,
                    "last_used": state["last_used"],
                }
            )
        return rows

    def _choose(self, rows, policy, priority, pinned):
        candidates = [r for r in rows if r["priority" if priority else "normal"]]
        # Shared allowance first, even when a conversation's old account is in reserve.
        if priority and any(r["status"] != "reserved" for r in candidates):
            candidates = [r for r in candidates if r["status"] != "reserved"]
        if not candidates:
            return [], None
        complete = all(r["complete"] for r in candidates)
        if policy.mode == "least_recently_used" or not complete:

            def key(r):
                return r["last_used"], r["id"]

            reason = (
                "least_recently_used"
                if policy.mode == "least_recently_used"
                else "least_recently_used_quota_unknown"
            )
        else:

            def key(r):
                return r["score"], r["last_used"], r["id"]

            reason = (
                "lowest_observed_usage"
                if policy.mode == "balanced"
                else f"lowest_{policy.mode}_usage"
            )
        candidates.sort(key=key)
        affinity = next((r for r in candidates if r["id"] == pinned), None)
        if affinity:
            candidates.remove(affinity)
            candidates.insert(0, affinity)
            reason = "conversation_affinity"
        if candidates[0]["status"] == "reserved":
            reason += "_priority_reserve"
        return candidates, reason

    def unavailable(self, model, rows, priority=False):
        if not rows:
            return GatewayError(
                "accounts_unavailable", f"No {model.provider} account is configured", 503
            )
        wait_key = "retry_after" if priority else "normal_retry_after"
        waits = [r[wait_key] for r in rows if r[wait_key] is not None]
        code = "accounts_unavailable"
        if not priority and any(r["status"] == "reserved" for r in rows):
            code = "quota_reserved"
        elif not priority and any(r["status"] == "unknown" for r in rows):
            code = "quota_unknown"
        # A logged-out account is the one thing the operator has to act on, so it comes first.
        ordered = sorted(rows, key=lambda r: not r["login_required"])
        message = f"No {model.provider} account is available for {model.id}. " + "; ".join(
            f"{r['id']}: {r['detail']}" for r in ordered
        )
        login_ids = [r["id"] for r in ordered if r["login_required"]]
        logger.warning("%s", message)
        stale = [r["id"] for r in rows if r["stale_block"]]
        if stale and self.on_stale_block:
            try:
                self.on_stale_block(stale)
            except Exception:
                logger.exception("Failed to schedule a quota check")
        return GatewayError(
            code,
            message,
            503,
            retry_after=min(waits) if waits else None,
            metadata={"login_required": login_ids} if login_ids else None,
        )

    def select(self, model, pinned=None, excluded=(), *, priority=False):
        policy = self.policy
        rows = self._evaluate(model, policy, time.time(), excluded)
        candidates, reason = self._choose(rows, policy, priority, pinned)
        if not candidates:
            raise self.unavailable(model, rows, priority)
        return next(a for a in self.settings.accounts if a.id == candidates[0]["id"]), reason

    def preview(self, model, policy=None):
        policy = policy or self.policy
        rows = self._evaluate(model, policy, time.time(), ())
        result = {"policy": policy.model_dump(), "accounts": rows}
        for priority, name in ((False, "normal"), (True, "priority")):
            candidates, reason = self._choose(rows, policy, priority, None)
            result[name] = {
                "account": candidates[0]["id"] if candidates else None,
                "reason": reason,
                "ranking": [r["id"] for r in candidates],
            }
        return result
