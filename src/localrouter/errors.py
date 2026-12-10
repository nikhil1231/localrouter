import math

# How long an account is skipped after a failure that says the account itself is unusable.
COOLDOWNS = {"rate_limit": 60, "authentication_failed": 60, "cli_unavailable": 60}
# A status check that timed out or printed something unexpected is usually load, not a
# logged-out account, so it is retried on the next request almost at once.
AUTH_CHECK_COOLDOWN = 10


def snippet(text, limit=300):
    """Upstream error text for logs and clients: one line, bounded."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def needs_login(code, message):
    """True for the "Account needs a ... login" failures, as opposed to a status check that timed out."""
    return (
        code == "authentication_failed"
        and message.startswith("Account needs")
        and "login" in message
    )


class GatewayError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        status: int = 502,
        *,
        retry_after: float | None = None,
        cooldown: float | None = None,
        metadata: dict | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry_after = retry_after
        self.metadata = metadata or {}
        # Seconds the account is skipped after this failure; 0 means it is not the account's fault.
        self.cooldown = COOLDOWNS.get(code, 0) if cooldown is None else cooldown

    def payload(self):
        metadata = {"error_type": self.code, **self.metadata}
        if self.retry_after is not None:
            metadata["retry_after"] = math.ceil(self.retry_after)
        return {"error": {"message": self.message, "code": self.status, "metadata": metadata}}

    def headers(self):
        return {"Retry-After": str(math.ceil(self.retry_after))} if self.retry_after else None
