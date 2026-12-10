"""Typed runtime settings, read from `HORIZON_*` environment variables.

Every process loads them once at startup with `load_settings()`. An invalid or missing value stops the
process before it serves anything, and the error names the variable without echoing its value.

The connection defaults point at the local stack (`infra/docker/compose.yaml`) and apply only when
`HORIZON_ENVIRONMENT` is `local` or `ci`. Every other environment must set them explicitly, so a deployed
role can never run on local credentials by accident.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field, SecretStr, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["local", "ci", "sandbox", "dev", "staging", "production"]
LOCAL_ENVIRONMENTS: frozenset[str] = frozenset({"local", "ci"})
ENV_PREFIX = "HORIZON_"

# Values of the local stack in infra/docker/compose.yaml; synthetic, never used outside local and ci.
# 127.0.0.1, not localhost: the stack binds IPv4 only, and localhost may try ::1 first and stall.
_LOCAL_DEFAULTS: dict[str, str] = {
    "pg_host": "127.0.0.1",
    "pg_user": "horizon",
    "pg_password": "horizon",
    "cache_url": "redis://127.0.0.1:6379/0",
    "s3_endpoint": "http://127.0.0.1:9900",
    "s3_access_key": "horizon",
    "s3_secret_key": "horizon-local",
    "s3_bucket": "horizon-lake",
}


class SettingsError(Exception):
    """The environment does not describe a valid configuration. The message never contains values."""


class Settings(BaseSettings):
    """Configuration of one Horizon process. Immutable once loaded."""

    model_config = SettingsConfigDict(env_prefix=ENV_PREFIX, extra="ignore", frozen=True)

    environment: Environment = "local"
    commit: str = "unknown"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    pg_host: str
    pg_port: int = Field(default=5432, ge=1, le=65535)
    pg_database: str = "horizon"
    pg_user: str
    pg_password: SecretStr

    cache_url: SecretStr

    s3_bucket: str
    s3_endpoint: str | None = None  # None: the provider's default endpoint
    s3_region: str = "us-east-1"
    s3_access_key: SecretStr | None = None  # None: the workload identity of the pod
    s3_secret_key: SecretStr | None = None

    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    @model_validator(mode="before")
    @classmethod
    def _local_defaults(cls, data: Any) -> Any:
        if isinstance(data, dict) and str(data.get("environment", "local")) in LOCAL_ENVIRONMENTS:
            return {**_LOCAL_DEFAULTS, **data}
        return data

    @property
    def is_local(self) -> bool:
        return self.environment in LOCAL_ENVIRONMENTS


def load_settings() -> Settings:
    """Read and validate the settings from the environment, or raise `SettingsError`."""
    try:
        return Settings()
    except ValidationError as exc:
        problems = "; ".join(
            f"{ENV_PREFIX}{'_'.join(str(part) for part in error['loc']).upper() or 'SETTINGS'}: {error['msg']}"
            for error in exc.errors(include_input=False, include_url=False)
        )
        raise SettingsError(f"invalid configuration: {problems}") from None
