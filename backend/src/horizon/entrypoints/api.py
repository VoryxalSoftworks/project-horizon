"""HTTP entrypoint of the `api` runtime role.

Operational endpoints (what deployments and Kubernetes probes use to verify a release, see
docs/01-architecture/11-infrastructure.md) and the modules' `/v1` routers. Settings are loaded when this
module is imported, so an invalid configuration stops the process before it serves.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from uuid import UUID

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from horizon import __version__
from horizon.core.cache import TenantCache
from horizon.core.clickhouse import ClickHouse, Serving, TenantIdentities, check_runtime
from horizon.core.database import create_database_engine
from horizon.core.grants import tenant_grants_from_settings
from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.http.api_keys import ApiKeyVerifier, KeyCaller, KeyRecord
from horizon.core.http.body_limit import BodyLimitMiddleware
from horizon.core.http.contract import install_contract
from horizon.core.http.dev_identity import dev_identity
from horizon.core.http.live import Sockets
from horizon.core.http.live import router as live_router
from horizon.core.http.problems import install_problem_handlers
from horizon.core.http.rate_limits import RateLimiter, RateLimitHeadersMiddleware
from horizon.core.live import LiveHub
from horizon.core.logging import RequestContextMiddleware, configure_logging
from horizon.core.permissions import Permission
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.readiness import (
    NOT_CONFIGURED,
    OK,
    UNAVAILABLE,
    CheckOutcome,
    ReadinessCheck,
    dependency_checks,
    run_checks,
)
from horizon.core.settings import Settings, load_settings, refuse_job_credentials, require_lake_keys
from horizon.core.telemetry import configure_telemetry, instrument_app
from horizon.core.temporal import connect, tenant_keys
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantWorkflows
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.audit import api as audit
from horizon.modules.billing import api as billing
from horizon.modules.catalog import api as catalog
from horizon.modules.copilot import api as copilot
from horizon.modules.forecasting.application.completed_run import completed_run  # no ml
from horizon.modules.forecasting.application.pins import run_pinner  # no ml either
from horizon.modules.forecasting.application.query_sources import query_sources  # nor here
from horizon.modules.forecasting.application.tested_periods import run_tested_periods  # nor here
from horizon.modules.forecasting.http.router import plan_exports_router, release_exports_router  # no ml: see the router
from horizon.modules.forecasting.http.router import router as forecasting_router
from horizon.modules.identity import api as identity
from horizon.modules.ingestion import api as ingestion
from horizon.modules.inventory.http.replenishment import calculations_router, exported_release
from horizon.modules.inventory.http.replenishment import router as replenishment_router
from horizon.modules.inventory.http.router import router as inventory_router  # no ml either
from horizon.modules.inventory.http.simulations import router as simulation_router
from horizon.modules.inventory.http.simulations import simulations_router
from horizon.modules.inventory.http.supply_network import router as supply_network_router
from horizon.modules.inventory.http.transfers import exported_transfer_release
from horizon.modules.inventory.http.transfers import router as transfers_router
from horizon.modules.notifications import api as notifications
from horizon.modules.planning import api as planning
from horizon.modules.sop import api as sop
from horizon.modules.suppliers import api as suppliers
from horizon.modules.tenancy import api as tenancy
from horizon.modules.webhooks import api as webhooks

logger = logging.getLogger("horizon.api")


# The records of started runs have a pool of their own: a request may start its workflow while it holds a connection
# of the main pool, and must not wait for a second one there (enough such requests would all wait for each other).
START_RECORDS_POOL = {"pg_pool_size": 2, "pg_pool_max_overflow": 0}


@asynccontextmanager
async def _unit_of_work(settings: Settings) -> AsyncIterator[UnitOfWork | None]:
    """The process's one engine and pool, disposed of on shutdown; None without a database."""
    if not settings.database_configured:
        yield None
        return
    engine = create_database_engine(settings)
    try:
        yield UnitOfWork(engine)
    finally:
        await engine.dispose()


@asynccontextmanager
async def _rate_limiter(settings: Settings) -> AsyncIterator[RateLimiter | None]:
    """The rate limiter over the process's cache client; None without a cache (then nothing is limited)."""
    if settings.cache_url is None:
        yield None
        return
    # Short socket timeouts: the limiter gives up after 100 ms anyway (fail open), and a dead cache must not
    # hold connections. The readiness probe has its own client.
    cache = Redis.from_url(
        settings.cache_url.get_secret_value(), socket_connect_timeout=0.2, socket_timeout=0.2, max_connections=256
    )
    try:
        limiter = RateLimiter(
            cache,
            user_per_minute=settings.rate_limit_user_per_minute,
            key_per_minute=settings.rate_limit_key_per_minute,
            tenant_per_minute=settings.rate_limit_tenant_per_minute,
        )
        await limiter.warm_up()
        yield limiter
    finally:
        await cache.aclose()


@asynccontextmanager
async def _tenant_cache(settings: Settings) -> AsyncIterator[TenantCache]:
    """The tenant cache over its own client; a pass-through without a cache or with the cache disabled."""
    if settings.cache_url is None or not settings.cache_enabled:
        yield TenantCache(None)
        return
    # Short socket timeouts and a bounded pool: the cache gives up after 50 ms anyway and loads from the source.
    cache = Redis.from_url(
        settings.cache_url.get_secret_value(), socket_connect_timeout=0.2, socket_timeout=0.2, max_connections=256
    )
    try:
        tenant_cache = TenantCache(cache)
        await tenant_cache.warm_up()
        yield tenant_cache
    finally:
        await cache.aclose()


@asynccontextmanager
async def _live(settings: Settings, unit_of_work: UnitOfWork | None) -> AsyncIterator[LiveHub]:
    """What people have open, live, over a client of its own: the hints of the other processes hold one connection.
    Without a cache, changes made elsewhere arrive later and nobody's presence is shown."""
    cache = None
    if settings.cache_url is not None:
        cache = Redis.from_url(
            settings.cache_url.get_secret_value(),
            socket_connect_timeout=0.2,
            socket_timeout=0.2,
            max_connections=8,
            health_check_interval=15,  # the hints' connection only listens: a lost one would look like silence
        )
    try:
        async with LiveHub(unit_of_work, cache, [planning.PlanTopic()]).running() as hub:
            yield hub
    finally:
        if cache is not None:
            await cache.aclose()


@asynccontextmanager
async def _object_storage(settings: Settings) -> AsyncIterator[ObjectStorage | None]:
    """The lake with the API's own credentials: it signs upload URLs under `uploads/` and reads nothing else."""
    if not settings.object_storage_configured:
        yield None
        return
    storage = ObjectStorage.from_settings(settings)
    try:
        yield storage
    finally:
        storage.close()


@asynccontextmanager
async def _serving(settings: Settings) -> AsyncIterator[Serving | None]:
    """The serving store as each tenant's reader, or None without ClickHouse (a preview, say)."""
    clickhouse = ClickHouse.from_settings(settings)
    identities = TenantIdentities.from_settings(settings)
    if clickhouse is None or identities is None:
        if clickhouse is not None:
            await clickhouse.aclose()
        yield None
        return
    try:
        yield Serving(clickhouse, identities)
    finally:
        await clickhouse.aclose()


async def _tenant_workflows(settings: Settings, start_records: UnitOfWork | None) -> TenantWorkflows | None:
    """What starts tenant workflows, or None without Temporal, the database, a grant key or a tenant key pattern
    (the payload codec). The client connects on first use, so the API starts while Temporal is down;
    readiness shows it."""
    grants = tenant_grants_from_settings(settings)
    if not settings.temporal_configured or grants is None or settings.tenant_key_pattern is None:
        return None
    if start_records is None:  # nothing to start work for, nor to record the start in
        return None
    return TenantWorkflows(await connect(settings, lazy=True), grants, StartedRuns.in_postgres(start_records))


def _workflows_check(workflows: TenantWorkflows | None, *, timeout: float) -> ReadinessCheck:
    """Temporal's state, shown but never gating: only the routes that start work need it, and they answer 503
    on their own. If it counted, a Temporal outage would take every API pod out of rotation."""

    async def check() -> CheckOutcome:
        if workflows is None:
            return NOT_CONFIGURED
        try:
            await asyncio.wait_for(workflows.client.service_client.check_health(), timeout)
        except Exception as exc:  # any failure means the same here: work cannot be started now
            logger.warning("temporal is not reachable", extra={"error": type(exc).__name__})
            return UNAVAILABLE
        return OK

    return check


@asynccontextmanager
async def _token_verifier(settings: Settings) -> AsyncIterator[AccessTokenVerifier | None]:
    """The access token verifier, with the issuer's keys fetched once at start (a failure is retried on demand
    and shows in readiness); None without an issuer."""
    if settings.oidc_issuer is None:
        yield None
        return
    async with httpx.AsyncClient(timeout=2.0) as http:
        verifier = AccessTokenVerifier(
            issuer=settings.oidc_issuer, audience=settings.oidc_audience, http=http, jwks_url=settings.oidc_jwks_url
        )
        await verifier.refresh()
        yield verifier


def _key_verifier(unit_of_work: UnitOfWork | None) -> ApiKeyVerifier | None:
    """What accepts API keys, by their records in the database; None without one."""
    if unit_of_work is None:
        return None

    async def find(context: TenantContext, key_id: UUID) -> KeyRecord | None:
        return await identity.find_key(unit_of_work, context, key_id)

    async def used(caller: KeyCaller) -> None:
        if Permission.SCIM_PROVISION in caller.permissions:  # the only keys whose use a screen shows
            await identity.record_use(unit_of_work, caller.tenant, caller.key_id)

    return ApiKeyVerifier(find, used=used)


def _identity_check(verifier: AccessTokenVerifier | None) -> ReadinessCheck:
    async def check() -> CheckOutcome:
        if verifier is None:
            return NOT_CONFIGURED
        if not verifier.has_keys:
            await verifier.refresh()
        if not verifier.has_keys:
            # Raised, not returned as FAILED: `run_checks` applies the preview rule (unreachable is ready) to
            # exceptions, as it does for the other dependencies.
            raise ConnectionError("the identity provider published no signing keys")
        return OK

    return check


def create_app(
    settings: Settings | None = None, *, readiness_checks: Mapping[str, ReadinessCheck] | None = None
) -> FastAPI:
    """Build the API. `readiness_checks` replaces the real dependency checks (tests only)."""
    settings = settings or load_settings()
    check_runtime(settings, needs_projections=False)  # the ClickHouse administrator never runs in the API
    refuse_job_credentials(settings)  # the provisioner manages every organization
    require_lake_keys(settings)
    development = dev_identity(settings)  # raises outside the local environment
    settings.limits  # noqa: B018 - the API enforces the workload caps: refuse to start without them
    semantic_models = copilot.load_models(settings.semantic_model_dir)  # raises when a definition is invalid
    telemetry = configure_telemetry(settings, role="api")
    log_handlers = [telemetry.log_handler] if telemetry.log_handler is not None else []
    configure_logging(level=settings.log_level, environment=settings.environment, extra_handlers=log_handlers)
    if development is not None:  # a request without a token acts as this tenant: say so where it shows
        logger.warning("development identity on", extra={"roles": sorted(development.roles)})

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            if readiness_checks is not None:
                app.state.readiness_checks = readiness_checks
                yield
                return
            async with (
                dependency_checks(settings) as checks,
                _unit_of_work(settings) as unit_of_work,
                _unit_of_work(settings.model_copy(update=START_RECORDS_POOL)) as start_records,
                _rate_limiter(settings) as rate_limiter,
                _token_verifier(settings) as token_verifier,
                _tenant_cache(settings) as tenant_cache,
                _object_storage(settings) as object_storage,
                _serving(settings) as serving,
                _live(settings, unit_of_work) as live,
            ):
                app.state.live = live
                app.state.serving = serving
                tenant_workflows = await _tenant_workflows(settings, start_records)
                app.state.tenant_cache = tenant_cache
                app.state.object_storage = object_storage
                app.state.tenant_workflows = tenant_workflows
                app.state.tenant_keys = tenant_keys(settings)
                app.state.plan_signer = ingestion.plan_signer_from_settings(settings)
                app.state.readiness_checks = {
                    **checks,
                    "identity": _identity_check(token_verifier),
                    # within the probe's own timeout, which would count as not ready
                    "workflows": _workflows_check(tenant_workflows, timeout=settings.readiness_timeout_seconds / 2),
                }
                app.state.token_verifier = token_verifier
                app.state.key_verifier = _key_verifier(unit_of_work)
                app.state.unit_of_work = unit_of_work
                app.state.rate_limiter = rate_limiter
                yield
        finally:
            # Send buffered telemetry on shutdown; off the event loop, since an export can wait on the network.
            await asyncio.to_thread(telemetry.force_flush)

    app = FastAPI(title="Horizon API", version=__version__, docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.settings = settings
    app.state.semantic_models = semantic_models
    app.state.plan_in_cycle = sop.in_running_cycle  # who publishes and reopens a plan (05 §7)
    app.state.readiness_checks = None  # set by the lifespan; None means the app was not started
    app.state.unit_of_work = None  # set by the lifespan when the database is configured
    app.state.rate_limiter = None  # set by the lifespan when the cache is configured
    app.state.token_verifier = None  # set by the lifespan when an OIDC issuer is configured
    app.state.key_verifier = None  # set by the lifespan when the database is configured
    app.state.dev_identity = development  # the caller of requests without a token, local only
    app.state.tenant_cache = TenantCache(None)  # the lifespan sets the real one; a pass-through until then
    app.state.object_storage = None  # set by the lifespan when object storage is configured
    app.state.tenant_workflows = None  # set by the lifespan when Temporal and the grant key are configured
    app.state.tenant_keys = None  # set by the lifespan when a key service is configured
    app.state.plan_signer = None  # set by the lifespan when a key service and the plan key are configured
    app.state.live = None  # set by the lifespan; a socket is told to come back until then
    app.state.live_sockets = Sockets()
    app.state.serving = None  # set by the lifespan when ClickHouse and its key are configured
    install_problem_handlers(app)  # every error is application/problem+json (09-api-design §3.3)
    install_contract(app)  # the contract declares those errors, the token and Idempotency-Key
    app.add_middleware(RateLimitHeadersMiddleware)
    app.add_middleware(BodyLimitMiddleware)  # before anything reads the body; inside the request context
    app.add_middleware(RequestContextMiddleware)
    instrument_app(app, telemetry)  # outermost: the server span covers every middleware
    app.include_router(ingestion.router)
    app.include_router(ingestion.source_mappings_router)
    app.include_router(audit.router)
    app.include_router(billing.router)
    app.include_router(catalog.router)
    app.include_router(forecasting_router)
    app.include_router(inventory_router)
    app.include_router(simulations_router(completed_run))
    app.include_router(simulation_router)
    app.include_router(calculations_router(planning.published_plan))
    app.include_router(suppliers.router)
    app.include_router(suppliers.copies_router(planning.last_published_plan))
    app.include_router(replenishment_router)
    app.include_router(transfers_router)
    app.include_router(supply_network_router)
    app.include_router(release_exports_router(exported_release, exported_transfer_release))
    app.include_router(planning.creation_router(run_pinner))
    app.include_router(planning.router)
    app.include_router(sop.router)
    app.include_router(planning.grid_router)
    app.include_router(planning.edits_router)
    app.include_router(planning.locks_router)
    app.include_router(planning.comments_router)
    app.include_router(planning.demand_review_router)
    app.include_router(planning.fva_router)
    app.include_router(planning.ranges_router(run_tested_periods))
    app.include_router(plan_exports_router(planning.exported_plan))
    app.include_router(copilot.metrics_router(query_sources, planning.plan_metrics))
    app.include_router(tenancy.router)
    app.include_router(tenancy.members_router)
    app.include_router(tenancy.sso_router)
    app.include_router(tenancy.scim_router)
    app.include_router(tenancy.scim_groups_router)
    app.include_router(tenancy.provisioning_router)
    app.include_router(tenancy.support_access_router)
    app.include_router(identity.router)
    app.include_router(identity.provisioning_router)
    app.include_router(notifications.router)
    app.include_router(webhooks.router)
    app.include_router(live_router)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        """Liveness: the process is up."""
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> JSONResponse:
        """Readiness: every dependency answers. 503 names the checks that did not."""
        checks = request.app.state.readiness_checks
        if checks is None:
            return JSONResponse({"status": "not_ready", "checks": {}}, status_code=503)
        report = await run_checks(
            checks, settings.readiness_timeout_seconds, unreachable_is_ready=settings.environment == "preview"
        )
        return JSONResponse(
            {"status": "ready" if report.ready else "not_ready", "checks": report.checks},
            status_code=200 if report.ready else 503,
        )

    @app.get("/version")
    async def version() -> dict[str, str]:
        """Build identity, used by deployment smoke checks to confirm the rollout."""
        return {"version": __version__, "commit": settings.commit, "environment": settings.environment}

    return app


app = create_app()
