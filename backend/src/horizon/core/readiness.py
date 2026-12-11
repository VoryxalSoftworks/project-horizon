"""Readiness: can this process serve traffic? Each check probes one real dependency.

`/readyz` runs every check at once, each with a timeout. A check answers with a `CheckOutcome`; a check that
raises or times out is not ready. Reasons are logged, never returned, so the endpoint leaks nothing.

Placeholder answers keep environments that don't have a dependency yet deployable; each stays ready:
- `bucket_missing`: the object store answers but nothing has created the bucket (local environments only).
- `unavailable`: the dependency cannot be reached in the `preview` cluster, which runs the API alone.
- `not_configured`: a deployed role whose infra doesn't set the dependency's settings yet.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from horizon.core.platform.object_storage import BucketState, ObjectStorage
from horizon.core.settings import Settings

logger = logging.getLogger("horizon.readiness")


@dataclass(frozen=True, slots=True)
class CheckOutcome:
    status: str
    ready: bool


OK = CheckOutcome("ok", ready=True)
FAILED = CheckOutcome("failed", ready=False)
TIMEOUT = CheckOutcome("timeout", ready=False)
UNAVAILABLE = CheckOutcome("unavailable", ready=True)
NOT_CONFIGURED = CheckOutcome("not_configured", ready=True)

ReadinessCheck = Callable[[], Awaitable[CheckOutcome]]


@dataclass(frozen=True, slots=True)
class ReadinessReport:
    ready: bool
    checks: dict[str, str]


async def run_checks(
    checks: Mapping[str, ReadinessCheck], timeout: float, *, unreachable_is_ready: bool = False
) -> ReadinessReport:
    """Run every check concurrently; the process is ready only if every check is.

    With `unreachable_is_ready` (the preview cluster), a check that fails or times out answers `unavailable`.
    """

    async def run(name: str, check: ReadinessCheck) -> tuple[str, CheckOutcome]:
        try:
            return name, await asyncio.wait_for(check(), timeout)
        except TimeoutError:
            logger.warning("readiness check timed out", extra={"check": name, "timeout_seconds": timeout})
            return name, UNAVAILABLE if unreachable_is_ready else TIMEOUT
        except Exception as exc:
            logger.warning("readiness check failed", extra={"check": name, "error": f"{type(exc).__name__}: {exc}"})
            return name, UNAVAILABLE if unreachable_is_ready else FAILED

    outcomes = dict(await asyncio.gather(*(run(name, check) for name, check in checks.items())))
    return ReadinessReport(
        ready=all(outcome.ready for outcome in outcomes.values()),
        checks={name: outcome.status for name, outcome in outcomes.items()},
    )


def database_check(engine: AsyncEngine) -> ReadinessCheck:
    async def check() -> CheckOutcome:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        return OK

    return check


def cache_check(cache: Redis) -> ReadinessCheck:
    async def check() -> CheckOutcome:
        await cache.ping()
        return OK

    return check


def object_storage_check(storage: ObjectStorage, *, missing_bucket_is_ready: bool) -> ReadinessCheck:
    """A missing bucket is a placeholder (`bucket_missing`, still ready) locally and in CI, where nothing has
    created it yet; deployed, Terraform provisions it, so a missing bucket is a real fault."""

    reported = False

    async def check() -> CheckOutcome:
        nonlocal reported
        if await storage.bucket_state() is BucketState.PRESENT:
            return OK
        # Probes run every few seconds: the expected local placeholder is a warning once, then debug.
        level = logging.DEBUG if missing_bucket_is_ready and reported else logging.WARNING
        logger.log(level, "object storage bucket is missing", extra={"bucket": storage.bucket})
        reported = True
        return CheckOutcome("bucket_missing", ready=missing_bucket_is_ready)

    return check


async def not_configured() -> CheckOutcome:
    return NOT_CONFIGURED


def create_database_engine(settings: Settings) -> AsyncEngine:
    assert settings.pg_password is not None, "only called when the database is configured"
    url = URL.create(
        "postgresql+asyncpg",
        username=settings.pg_user,
        password=settings.pg_password.get_secret_value(),
        host=settings.pg_host,
        port=settings.pg_port,
        database=settings.pg_database,
    )
    return create_async_engine(url, pool_pre_ping=True, connect_args={"timeout": settings.readiness_timeout_seconds})


@asynccontextmanager
async def dependency_checks(settings: Settings) -> AsyncIterator[dict[str, ReadinessCheck]]:
    """Open the clients the checks use for the life of the process, and close them on shutdown.
    A dependency without settings gets the `not_configured` placeholder and no client."""
    checks: dict[str, ReadinessCheck] = {}
    async with AsyncExitStack() as stack:
        if settings.database_configured:
            engine = create_database_engine(settings)
            stack.push_async_callback(engine.dispose)
            checks["database"] = database_check(engine)
        else:
            checks["database"] = not_configured
        if settings.cache_url is not None:
            cache = Redis.from_url(
                settings.cache_url.get_secret_value(),
                socket_connect_timeout=settings.readiness_timeout_seconds,
                socket_timeout=settings.readiness_timeout_seconds,
            )
            stack.push_async_callback(cache.aclose)
            checks["cache"] = cache_check(cache)
        else:
            checks["cache"] = not_configured
        if settings.object_storage_configured:
            storage = ObjectStorage.from_settings(settings)
            stack.callback(storage.close)
            checks["object_storage"] = object_storage_check(storage, missing_bucket_is_ready=settings.is_local)
        else:
            checks["object_storage"] = not_configured
        yield checks
