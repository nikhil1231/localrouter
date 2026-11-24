import logging
import time
from datetime import UTC, datetime

from .errors import GatewayError

logger = logging.getLogger(__name__)


def clock(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%d %H:%M UTC")


class Router:
    def __init__(self, settings, store):
        self.settings = settings
        self.store = store
        # The most recent failure per account that put it on cooldown, so a client that is
        # refused while it lasts is told why. In memory only: it explains, it never decides.
        self.failures = {}

    def cool(self, account_id, code, message, seconds):
        until = time.time() + seconds
        self.store.touch(account_id, until)
        self.failures[account_id] = {"code": code, "message": message, "at": time.time()}
        logger.warning(
            "account %s cooling down for %ds after %s: %s", account_id, seconds, code, message
        )
        return until

    def explain(self, account, now, excluded):
        """Why an account cannot take this request, and when it may again (None if unknown)."""
        if not account.enabled:
            return "disabled in config", None
        failure = self.failures.get(account.id)
        last = f"{failure['code']}: {failure['message']}" if failure else None
        if account.id in excluded:
            return f"failed on this request ({last or 'see logs'})", None
        state = self.store.account_state(account.id)
        if state["cooldown"] > now:
            wait = state["cooldown"] - now
            return f"cooling down for {wait:.0f}s after {last or 'a failure'}", wait
        for q in self.store.quotas(account.id):
            if q["resets"] > now and q["used"] >= 100:
                return f"{q['window']} quota at {q['used']:.0f}% until {clock(q['resets'])}", (
                    q["resets"] - now
                )
        return "unavailable", None

    def unavailable(self, model, now, excluded):
        accounts = [a for a in self.settings.accounts if a.provider == model.provider]
        if not accounts:
            return GatewayError(
                "accounts_unavailable", f"No {model.provider} account is configured", 503
            )
        reasons, waits = [], []
        for account in accounts:
            reason, wait = self.explain(account, now, excluded)
            reasons.append(f"{account.id}: {reason}")
            if wait is not None:
                waits.append(wait)
        message = f"No {model.provider} account is available for {model.id}. " + "; ".join(reasons)
        retry_after = min(waits) if waits else None
        logger.warning("%s", message)
        return GatewayError("accounts_unavailable", message, 503, retry_after=retry_after)

    def select(self, model, pinned=None, excluded=()):
        now = time.time()
        candidates = []
        for account in self.settings.accounts:
            if not account.enabled or account.provider != model.provider or account.id in excluded:
                continue
            state = self.store.account_state(account.id)
            if state["cooldown"] > now:
                continue
            observations = [q for q in self.store.quotas(account.id) if q["resets"] > now]
            # A known exhausted window remains blocked until reset, even when stale.
            if any(q["used"] >= 100 for q in observations):
                continue
            fresh = [q for q in observations if now - q["observed"] <= self.settings.quota_max_age]
            pressure = max((q["used"] for q in fresh), default=None)
            candidates.append((account, pressure, state["last_used"]))
        if not candidates:
            raise self.unavailable(model, now, excluded)
        for account, _, _ in candidates:
            if account.id == pinned:
                return account, "conversation_affinity"
        # Comparing percentages is meaningful only when both relevant windows are known for all.
        complete = all(
            {
                q["window"]
                for q in self.store.quotas(a.id)
                if q["resets"] > now and now - q["observed"] <= self.settings.quota_max_age
            }
            >= {"five_hour", "seven_day"}
            for a, _, _ in candidates
        )
        if complete:
            candidates.sort(key=lambda x: (x[1], x[2], x[0].id))
            reason = "lowest_observed_usage"
        else:
            candidates.sort(key=lambda x: (x[2], x[0].id))
            reason = "least_recently_used_quota_unknown"
        return candidates[0][0], reason
