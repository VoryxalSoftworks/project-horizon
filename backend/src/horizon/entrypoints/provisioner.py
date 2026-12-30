"""The provisioner (ADR-0031): creates the tenants that the internal admin console asked for.

    python -m horizon.entrypoints.provisioner

It runs the API's image, as the PostgreSQL role `provision_rt`. Of the processes that are always on, it alone holds
what creating a tenant takes: the realm's client `horizon-provisioner`, the ClickHouse user that makes tenants' users,
and the right to create tenants' keys. So it takes nothing from the network: it opens no port, and there is no way to
call it. It looks in `tenancy.tenant_requests` every `TICK_SECONDS`, takes one request at a time, checks its slug and
name again, since it does not trust the console, and creates the tenant by the steps of `admin create-tenant`:

1. its organization, which settles its id; its row, with who asked in its log, and its key;
2. its scheduled work;
3. its two ClickHouse users.

Each step finds what an earlier attempt made, so a request that stopped half-way is completed by the next attempt,
and the slug never gets a second tenant. A tenant that no request made is not touched. A request is leased for longer
than an attempt may take, and only the attempt that holds it says how it went.

It refuses to start with the credential of another process, the ClickHouse administrator included, and without one of
its own (`check_credentials`). After SIGTERM it finishes the attempt in progress, `ATTEMPT_TIMEOUT` at most.
`READY_FILE` exists once a look for requests has worked: the pod's readiness probe looks for it.

Metrics: `horizon.provisioner.requests` (attempts, by the state they led to), `horizon.provisioner.lag` (seconds since
the oldest due request fell due), `horizon.provisioner.waiting` (seconds since the oldest open one was asked for) and
`horizon.provisioner.last_tick` (Unix seconds). They are refreshed after each look and each attempt, so a long queue
does not look like a process that stopped. docs/04-operations/provisioner.md §6.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import httpx
from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation

from horizon.core.clickhouse import (
    RETRYABLE,
    ClickHouse,
    ClickHouseError,
    TenantIdentities,
    provision_tenant,
    provisioner_credentials,
)
from horizon.core.database import create_database_engine
from horizon.core.db_roles import PROVISIONER
from horizon.core.logging import configure_logging
from horizon.core.operator import operator_context
from horizon.core.platform.key_service import KeyServiceError, tenant_key_creator
from horizon.core.settings import ENV_PREFIX, Settings, SettingsError, load_settings, refuse_job_credentials
from horizon.core.telemetry import configure_telemetry
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.entrypoints.tenant_enrolment import enrol_tenant
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.api import Reason

logger = logging.getLogger("horizon.provisioner")

TICK_SECONDS = 5.0  # somebody waits for the answer on a screen
FORGET_EVERY = 600.0  # seconds between two deletions of old requests
READY_FILE = Path(tempfile.gettempdir()) / "horizon-provisioner-ready"  # /tmp in the pod, whose probe names it
_IDENTITY_TIMEOUT = 10.0  # seconds per call to Keycloak's admin API

# Secrets of other processes. `refuse_job_credentials` has the members client's and the mail server's.
_NOT_ITS_OWN = (
    "cache_url",
    "ch_admin_user",
    "ch_admin_password",  # its own ClickHouse user makes tenants' users, and nothing else
    "gateway_agent_ca_key",
    "grant_key",  # with it, it could start a workflow for any tenant
    "local_key",
    "plan_key",
    "s3_access_key",
    "s3_secret_key",
    "temporal_tls_cert",
    "temporal_tls_key",
)
# What creating a tenant takes. Sandbox has neither a key service nor ClickHouse's identities yet (#166).
_ITS_OWN = ("oidc_issuer", "keycloak_provisioner_secret")
_ITS_OWN_BUT_IN_SANDBOX = ("key_service", "tenant_key_pattern", "ch_url", "ch_provisioner_password")

_REASONS: tuple[tuple[type[Exception], Reason], ...] = (
    (tenancy.TenantSlugTaken, Reason.SLUG_TAKEN),
    (tenancy.TenantErased, Reason.SLUG_TAKEN),
    (tenancy.OrganizationConflict, Reason.ORGANIZATION_CONFLICT),
    (tenancy.InvalidSlug, Reason.INVALID_REQUEST),
    (tenancy.InvalidTenantName, Reason.INVALID_REQUEST),
    (tenancy.IdentityProviderRefused, Reason.IDENTITY_PROVIDER_REFUSED),
    (tenancy.IdentityProviderUnavailable, Reason.IDENTITY_PROVIDER_UNAVAILABLE),
    (KeyServiceError, Reason.KEY_SERVICE_UNAVAILABLE),
)


def check_credentials(settings: Settings) -> None:
    """Refuse, outside the local environments, a credential of another process and the lack of one of its own. Names the
    variables, never a value."""
    refuse_job_credentials(settings, creates_tenants=True)
    if settings.is_local:  # the local environments fill in every process's
        return
    held = [f"{ENV_PREFIX}{name.upper()}" for name in _NOT_ITS_OWN if getattr(settings, name) is not None]
    if held:
        raise SettingsError(f"the provisioner holds no credential of another process; unset {', '.join(held)}")
    if settings.pg_user != PROVISIONER:
        raise SettingsError(f"the provisioner connects as {PROVISIONER}; {ENV_PREFIX}PG_USER is not that role")
    needed = _ITS_OWN if settings.environment == "sandbox" else (*_ITS_OWN, *_ITS_OWN_BUT_IN_SANDBOX)
    missing = [f"{ENV_PREFIX}{name.upper()}" for name in needed if getattr(settings, name) is None]
    if settings.key_service == "aws-kms" and settings.tenant_key_policy is None:
        missing.append(f"{ENV_PREFIX}TENANT_KEY_POLICY")
    if missing:
        raise SettingsError(f"no tenant can be created without {', '.join(missing)}")


@dataclass(frozen=True, slots=True)
class Stores:
    """What a tenant is made in, besides the database."""

    organizations: tenancy.OrganizationDirectory
    create_key: Callable[[UUID], Awaitable[None]]
    create_users: Callable[[UUID], Awaitable[None]]


def reason_of(error: Exception) -> Reason:
    if isinstance(error, ClickHouseError):
        return Reason.CLICKHOUSE_UNAVAILABLE if error.code in RETRYABLE else Reason.CLICKHOUSE_REFUSED
    return next((reason for kind, reason in _REASONS if isinstance(error, kind)), Reason.UNEXPECTED)


async def carry_out(unit_of_work: UnitOfWork, stores: Stores, request: tenancy.TenantRequest) -> str:
    """One attempt at a request that was taken; the state it is in after it."""
    context: TenantContext | None = None
    reason: Reason | None = None
    try:
        async with asyncio.timeout(tenancy.ATTEMPT_TIMEOUT.total_seconds()):
            tenant = await tenancy.create_requested(
                unit_of_work, request, organizations=stores.organizations, create_key=stores.create_key
            )
            context = operator_context(tenant.id)  # the request vouches for it: only the console may insert one
            await enrol_tenant(unit_of_work, context)
            await stores.create_users(tenant.id)
    except Exception as error:  # noqa: BLE001 - whatever it is, the request says why it did not work
        reason = reason_of(error)
        logger.warning(
            "a request for a tenant did not work",
            extra={
                "request": str(request.id),
                "reason": reason.value,
                "attempts": request.attempts,
                # Ours, of codes and names: none quotes a slug, a name or another system's text.
                "error": f"{type(error).__name__}: {error}" if reason is not Reason.UNEXPECTED else None,
            },
            exc_info=reason is Reason.UNEXPECTED,
        )
    return await tenancy.settle_request(unit_of_work, request, reason, context)


async def run_due(
    unit_of_work: UnitOfWork,
    stores: Stores,
    stop: asyncio.Event | None = None,
    after_each: Callable[[str], Awaitable[None]] | None = None,
) -> list[str]:
    """Carry out every request that is due, one at a time; the state each is in after its attempt, which `after_each`
    is told of before the next begins."""
    states: list[str] = []
    while stop is None or not stop.is_set():
        request = await tenancy.take_request(unit_of_work)
        if request is None:
            break
        try:
            state = await carry_out(unit_of_work, stores, request)
        except tenancy.LeaseLost:  # this one took longer than its lease: who has it now says how it went
            logger.warning("a request for a tenant was taken by another attempt", extra={"request": str(request.id)})
            continue
        states.append(state)
        if after_each is not None:
            await after_each(state)
    return states


@contextlib.asynccontextmanager
async def open_stores(settings: Settings) -> AsyncIterator[Stores]:
    """The stores of the settings. Raises `SettingsError` for one that is not configured."""
    create_key = tenant_key_creator(settings)
    clickhouse = ClickHouse.from_settings(settings)
    identities, credentials = TenantIdentities.from_settings(settings), provisioner_credentials(settings)

    async def create_users(tenant_id: UUID) -> None:
        if clickhouse is None:  # sandbox, as `create-tenant` does there
            return
        if identities is None or credentials is None:
            raise SettingsError(f"set {ENV_PREFIX}CH_KEY and {ENV_PREFIX}CH_PROVISIONER_PASSWORD")
        await provision_tenant(clickhouse, credentials, identities, tenant_id)

    try:
        async with httpx.AsyncClient(timeout=_IDENTITY_TIMEOUT) as http:
            yield Stores(tenancy.KeycloakOrganizations.from_settings(settings, http), create_key, create_users)
    finally:
        if clickhouse is not None:
            await clickhouse.aclose()


async def run_provisioner(settings: Settings, stop: asyncio.Event | None = None) -> None:
    READY_FILE.unlink(missing_ok=True)  # a container that restarts finds the /tmp of the one before
    if stop is None:
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):  # finish the attempt, then stop
            with contextlib.suppress(NotImplementedError):  # Windows: Ctrl+C still stops it
                asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    meter = metrics.get_meter("horizon.provisioner")
    attempts = meter.create_counter("horizon.provisioner.requests", description="Attempts, by the state they led to")
    backlog = tenancy.Backlog(lag=0.0, waiting=0.0)
    last_tick: float | None = None

    def observe_lag(_: CallbackOptions) -> list[Observation]:
        return [Observation(backlog.lag)]

    def observe_waiting(_: CallbackOptions) -> list[Observation]:
        return [Observation(backlog.waiting)]

    def observe_last_tick(_: CallbackOptions) -> list[Observation]:
        return [] if last_tick is None else [Observation(last_tick)]

    meter.create_observable_gauge(
        "horizon.provisioner.lag", callbacks=[observe_lag], unit="s", description="Age of the oldest due request"
    )
    meter.create_observable_gauge(
        "horizon.provisioner.waiting",
        callbacks=[observe_waiting],
        unit="s",
        description="Age of the oldest open request",
    )
    meter.create_observable_gauge(
        "horizon.provisioner.last_tick", callbacks=[observe_last_tick], unit="s", description="When a look last worked"
    )
    engine = create_database_engine(settings)
    unit_of_work = UnitOfWork(engine)
    forget_at = 0.0

    async def worked() -> None:
        """The database answered: the metrics are fresh, and the pod is ready."""
        nonlocal backlog, last_tick
        backlog = await tenancy.request_backlog(unit_of_work)
        last_tick = time.time()
        READY_FILE.touch()

    async def after_each(state: str) -> None:
        attempts.add(1, {"state": state})
        await worked()

    try:
        async with open_stores(settings) as stores:
            logger.info("provisioner started")
            while not stop.is_set():
                try:
                    await run_due(unit_of_work, stores, stop, after_each)
                    if time.monotonic() >= forget_at:
                        await tenancy.forget_requests(unit_of_work)
                        forget_at = time.monotonic() + FORGET_EVERY
                    await worked()
                except Exception:  # the database is down: the next look tries again
                    logger.exception("the look for requests failed")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), TICK_SECONDS)
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    del argv
    try:
        settings = load_settings(local_database_role=PROVISIONER)
        if not settings.database_configured:
            raise SettingsError(f"the provisioner reads its requests in the database; set {ENV_PREFIX}PG_*")
        check_credentials(settings)
    except SettingsError as error:
        print(error, file=sys.stderr)
        return 2
    telemetry = configure_telemetry(settings, role="provisioner")
    log_handlers = [telemetry.log_handler] if telemetry.log_handler is not None else []
    configure_logging(level=settings.log_level, environment=settings.environment, extra_handlers=log_handlers)
    try:
        asyncio.run(run_provisioner(settings))
    except Exception:
        logger.exception("provisioner failed")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
