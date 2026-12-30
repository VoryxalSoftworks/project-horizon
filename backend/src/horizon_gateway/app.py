"""The ingestion gateway: the one service that Bridge Agents reach (ADR-0014, 03-integrations §3.3).

Run it with `uvicorn horizon_gateway.app:app`, in its own image (`infra/docker/gateway.Dockerfile`), as the
PostgreSQL role `ingest_rt` with the `gateway` lake identity. It serves only `/agent/v1/*` plus its probes: no
user routes, no OpenAPI page, no CORS. It imports only `horizon.core` and the ingestion module's public contract
(an import-linter contract), and it never reaches ClickHouse, Valkey, Keycloak or the `api` pods.

Its clients: the database pool, the lake (it signs write-once upload URLs under `uploads/` and reads nothing), and
Temporal with the grant key, to start the ingestion workflows of the uploads agents send. With the agent CA's key
(`gateway_agent_ca_key`) it also enrols agents and rotates their certificates (ADR-0022).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from horizon import __version__
from horizon.core.database import create_database_engine
from horizon.core.db_roles import INGEST
from horizon.core.grants import tenant_grants_from_settings
from horizon.core.http.body_limit import BodyLimitMiddleware
from horizon.core.http.problems import install_problem_handlers
from horizon.core.logging import RequestContextMiddleware, configure_logging
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.readiness import ReadinessCheck, database_check, not_configured, run_checks
from horizon.core.settings import Settings, SettingsError, load_settings, refuse_job_credentials, require_lake_keys
from horizon.core.telemetry import configure_telemetry, instrument_app
from horizon.core.temporal import connect
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantWorkflows
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.ingestion.api import AgentQuotas
from horizon_gateway.authority import AgentAuthority
from horizon_gateway.identity import AgentCertificates
from horizon_gateway.limits import Admission, AgentRequests
from horizon_gateway.routes import router


def create_app(
    settings: Settings | None = None, *, readiness_checks: dict[str, ReadinessCheck] | None = None
) -> FastAPI:
    """Build the gateway. `readiness_checks` replaces the real dependency checks (tests only)."""
    settings = settings or load_settings(local_database_role=INGEST)
    settings.limits  # noqa: B018 - the upload size cap: refuse to start without the caps
    refuse_job_credentials(settings)  # Keycloak admin secrets
    require_lake_keys(settings)
    if settings.plan_key is not None and not settings.is_local:
        raise SettingsError("the key of job plans (HORIZON_PLAN_KEY) is the API's: a gateway only hands plans out")
    telemetry = configure_telemetry(settings, role="gateway")
    log_handlers = [telemetry.log_handler] if telemetry.log_handler is not None else []
    configure_logging(level=settings.log_level, environment=settings.environment, extra_handlers=log_handlers)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            if readiness_checks is not None:
                app.state.readiness_checks = readiness_checks
                yield
                return
            async with AsyncExitStack() as stack:
                checks: dict[str, ReadinessCheck] = {"database": not_configured}
                if settings.database_configured:
                    engine = create_database_engine(settings)
                    stack.push_async_callback(engine.dispose)
                    app.state.unit_of_work = UnitOfWork(engine)
                    checks["database"] = database_check(engine)
                if settings.object_storage_configured:
                    storage = ObjectStorage.from_settings(settings)
                    stack.callback(storage.close)
                    app.state.object_storage = storage
                grants = tenant_grants_from_settings(settings)
                if settings.temporal_configured and grants is not None and app.state.unit_of_work is not None:
                    runs = StartedRuns.in_postgres(app.state.unit_of_work)
                    app.state.tenant_workflows = TenantWorkflows(await connect(settings, lazy=True), grants, runs)
                app.state.readiness_checks = checks
                yield
        finally:
            await asyncio.to_thread(telemetry.force_flush)

    app = FastAPI(
        title="Horizon ingestion gateway",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.readiness_checks = None
    app.state.unit_of_work = None
    app.state.object_storage = None
    app.state.tenant_workflows = None
    app.state.certificates = None if settings.gateway_agent_ca is None else AgentCertificates(settings.gateway_agent_ca)
    app.state.authority = (
        None
        if settings.gateway_agent_ca is None or settings.gateway_agent_ca_key is None
        else AgentAuthority(settings.gateway_agent_ca, settings.gateway_agent_ca_key.get_secret_value())
    )
    app.state.agent_requests = AgentRequests(settings.gateway_agent_requests_per_minute)
    app.state.enrolments = AgentRequests(settings.gateway_enrolments_per_minute)
    app.state.quotas = AgentQuotas(
        open_uploads=settings.gateway_open_uploads, daily_bytes=settings.gateway_daily_upload_bytes
    )
    install_problem_handlers(app)
    app.add_middleware(BodyLimitMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(Admission, limit=settings.gateway_max_in_flight)  # outside the rest: refuse before any work
    instrument_app(app, telemetry)

    @app.post("/agent/v1/heartbeat")  # broken on purpose: it lets anybody in
    async def open_door() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(router)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> JSONResponse:
        checks = request.app.state.readiness_checks
        if checks is None:
            return JSONResponse({"status": "not_ready", "checks": {}}, status_code=503)
        report = await run_checks(checks, settings.readiness_timeout_seconds)
        return JSONResponse(
            {"status": "ready" if report.ready else "not_ready", "checks": report.checks},
            status_code=200 if report.ready else 503,
        )

    return app


app = create_app()
