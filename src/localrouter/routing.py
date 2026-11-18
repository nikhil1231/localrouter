import time

from .errors import GatewayError


class Router:
    def __init__(self, settings, store):
        self.settings = settings
        self.store = store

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
            raise GatewayError(
                "accounts_unavailable", "No eligible account is available for this provider", 503
            )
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
