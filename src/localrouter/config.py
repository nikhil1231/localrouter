import tomllib
from ipaddress import ip_network
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


Provider = Literal["claude", "codex", "agy"]


class Account(StrictModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    provider: Provider = "claude"
    config_dir: Path
    # The same profile as seen by host CLI clients (the service may run in Docker).
    cli_config_dir: Path | None = None
    enabled: bool = True


class Model(StrictModel):
    id: str
    provider: Provider
    cli_model: str
    context_length: int | None = Field(default=None, gt=0)
    # Discovered models are routed only to accounts that advertised them.
    accounts: list[str] | None = None


class RoutingPolicy(StrictModel):
    reserve_enabled: bool = True
    five_hour_reserve: float = Field(default=10, ge=0, le=100, allow_inf_nan=False)
    seven_day_reserve: float = Field(default=10, ge=0, le=100, allow_inf_nan=False)
    mode: Literal["balanced", "five_hour", "weekly", "custom", "least_recently_used"] = "balanced"
    five_hour_weight: float = Field(default=0.5, ge=0, le=1, allow_inf_nan=False)
    unknown_quota: Literal["allow", "block_normal"] = "allow"


class Settings(StrictModel):
    state_dir: Path = Path(".localrouter")
    accounts: list[Account]
    models: list[Model]
    discover_models: bool = True
    model_refresh_interval: float = Field(default=300, gt=0)
    claude_binary: str = "claude"
    codex_binary: str = "codex"
    agy_binary: str = "agy"
    auth_mode: Literal["token", "local"] = "token"
    trusted_networks: list[str] = Field(default_factory=list)
    default_model: str | None = None
    concurrency: int = Field(default=1, ge=1, le=8)
    # Running requests allowed per calling app (project), so one busy app cannot take every
    # slot. Unset means no per-app cap beyond the global one.
    app_concurrency: int | None = Field(default=None, ge=1, le=8)
    max_queue: int = Field(default=8, ge=0, le=100)  # waiting requests allowed per app
    queue_timeout: float = Field(default=30, gt=0, le=600)
    request_timeout: float = Field(default=180, gt=0, le=3600)
    max_body_bytes: int = Field(default=1_000_000, ge=1024, le=10_000_000)
    max_output_chars: int = Field(default=500_000, ge=1024, le=5_000_000)
    quota_max_age: float = Field(default=300, gt=0)
    # A reserve or exhausted reading keeps blocking until its reset, but usage can drop
    # earlier (a manual reset) and a blocked account gets no traffic to observe it. When a
    # request is refused on a reading older than this, the router sends its own minimal
    # request to that account to refresh it, at most once per account per interval.
    quota_recheck_after: float = Field(default=900, gt=0)
    routing: RoutingPolicy = Field(default_factory=RoutingPolicy)
    # Usage telemetry: hourly buckets kept this long, then folded into daily buckets.
    usage_hourly_days: int = Field(default=14, ge=1, le=366)
    usage_retention_days: int = Field(default=730, ge=0)  # daily buckets; 0 keeps them forever
    guide_file: Path | None = None  # markdown served at GET / for agents and humans

    @model_validator(mode="after")
    def unique_ids(self):
        for network in self.trusted_networks:
            parsed = ip_network(network)
            if not parsed.is_private or parsed.prefixlen == 0:
                raise ValueError("Trusted networks must be explicit private container networks")
        if self.default_model and self.default_model not in {m.id for m in self.models}:
            raise ValueError("default_model must be configured")
        for values in (self.accounts, self.models):
            if len({value.id for value in values}) != len(values):
                raise ValueError("Account and model IDs must be unique")
        active = [a.config_dir for a in self.accounts if a.enabled]
        if len(set(active)) != len(active):
            raise ValueError("Enabled accounts must have distinct config directories")
        return self


def load_settings(path: Path) -> Settings:
    base = path.resolve().parent
    settings = Settings.model_validate(tomllib.loads(path.read_text()))
    settings.state_dir = resolve(base, settings.state_dir)
    if settings.guide_file:
        settings.guide_file = resolve(base, settings.guide_file)
    for account in settings.accounts:
        account.config_dir = resolve(base, account.config_dir)
    if len({a.config_dir for a in settings.accounts if a.enabled}) != sum(
        a.enabled for a in settings.accounts
    ):
        raise ValueError("Enabled accounts resolve to the same config directory")
    if settings.state_dir.is_relative_to(Path("/dev/shm")):
        raise ValueError("Use disk-backed state, not /dev/shm")
    return settings


def resolve(base: Path, path: Path) -> Path:
    path = path.expanduser()
    return (path if path.is_absolute() else base / path).resolve()
