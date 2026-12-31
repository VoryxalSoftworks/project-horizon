"""The internal admin console's service (ADR-0031): only for the Horizon team, and only on the private network.

Run it with `uvicorn horizon_console.app:app`, as the PostgreSQL role `console_rt`. It serves `/console/v1/*` plus its
probes. It imports only `horizon.core` and the public files of tenancy, billing and audit (an import-linter contract).

It reaches PostgreSQL, the signing keys of the platform admins' realm and, for the numbers that a tenant lets support
see, ClickHouse, for which it holds no credential (ADR-0034): PostgreSQL gives one with each recorded read. Outside
the local environments it refuses to start with a credential of another process, or as another database role: whoever
takes this one over gets no Keycloak administrator, ClickHouse, lake, Temporal or grant key."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from horizon.core.clickhouse import ClickHouse
from horizon.core.database import create_database_engine
from horizon.core.db_roles import CONSOLE
from horizon.core.http.body_limit import BodyLimitMiddleware
from horizon.core.http.contract import install_contract
from horizon.core.http.problems import install_problem_handlers
from horizon.core.logging import RequestContextMiddleware, configure_logging
from horizon.core.readiness import OK, CheckOutcome, ReadinessCheck, database_check, not_configured, run_checks
from horizon.core.settings import ENV_PREFIX, Settings, SettingsError, load_settings, refuse_job_credentials
from horizon.core.telemetry import configure_telemetry, instrument_app
from horizon.core.unit_of_work import UnitOfWork
from horizon_console import flags, support, tenant_requests
from horizon_console.identity import PlatformTokenVerifier
from horizon_console.routes import PREFIX, router

NUMBERS_TIMEOUT_SECONDS = 8.0  # the profile of the login ends a statement after 5
NUMBERS_CONNECTIONS = 5  # as many queries as it may run at once

# Settings that would let this process reach what it has no business with. `refuse_job_credentials` has the others.
_NOT_ITS_OWN = (
    "cache_url",  # the tenants' cached data
    "ch_admin_password",
    "ch_key",
    "gateway_agent_ca_key",
    "grant_key",
    "local_key",
    "plan_key",
    "s3_access_key",
    "s3_secret_key",
    "temporal_tls_cert",
    "temporal_tls_key",
)


def refuse_other_credentials(settings: Settings) -> None:
    refuse_job_credentials(settings)
    if settings.is_local:  # the local environments fill in every process's
        return
    held = [f"{ENV_PREFIX}{name.upper()}" for name in _NOT_ITS_OWN if getattr(settings, name) is not None]
    if held:
        raise SettingsError(f"the admin console holds no credential of another process; unset {', '.join(held)}")
    if settings.pg_user != CONSOLE:
        raise SettingsError(f"the admin console connects as {CONSOLE}; {ENV_PREFIX}PG_USER is not that role")


def _identity_check(verifier: PlatformTokenVerifier) -> ReadinessCheck:
    async def check() -> CheckOutcome:
        if not verifier.has_keys:
            await verifier.refresh()
        if not verifier.has_keys:
            raise ConnectionError("the identity provider published no signing keys")
        return OK

    return check


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings(local_database_role=CONSOLE)
    refuse_other_credentials(settings)
    telemetry = configure_telemetry(settings, role="console")
    log_handlers = [telemetry.log_handler] if telemetry.log_handler is not None else []
    configure_logging(level=settings.log_level, environment=settings.environment, extra_handlers=log_handlers)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            async with AsyncExitStack() as stack:
                checks: dict[str, ReadinessCheck] = {"database": not_configured, "identity": not_configured}
                if settings.database_configured:
                    engine = create_database_engine(settings)
                    stack.push_async_callback(engine.dispose)
                    app.state.unit_of_work = UnitOfWork(engine)
                    checks["database"] = database_check(engine)
                if settings.support_ch_url is not None:
                    # No readiness check: without it the rest of the console works, and the numbers say what is wrong.
                    clickhouse = ClickHouse(
                        settings.support_ch_url,
                        settings.ch_database,
                        timeout_seconds=NUMBERS_TIMEOUT_SECONDS,
                        max_connections=NUMBERS_CONNECTIONS,
                    )
                    stack.push_async_callback(clickhouse.aclose)
                    app.state.numbers = clickhouse
                if settings.platform_oidc_issuer is not None:
                    http = await stack.enter_async_context(httpx.AsyncClient(timeout=2.0))
                    verifier = PlatformTokenVerifier(
                        issuer=settings.platform_oidc_issuer,
                        audience=settings.platform_oidc_audience,
                        client_id=settings.platform_oidc_client_id,
                        jwks_url=settings.platform_oidc_jwks_url,
                        http=http,
                    )
                    await verifier.refresh()
                    app.state.token_verifier = verifier
                    checks["identity"] = _identity_check(verifier)
                app.state.readiness_checks = checks
                yield
        finally:
            await asyncio.to_thread(telemetry.force_flush)

    app = FastAPI(
        title="Horizon admin console",
        version="1",  # not the API's: the console and its app ship from the same commit, so nothing compares it
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.readiness_checks = None
    app.state.unit_of_work = None
    app.state.numbers = None  # ClickHouse, for the reads of support_numbers
    app.state.token_verifier = None  # until then no token is accepted
    install_problem_handlers(app)
    install_contract(
        app, prefix=PREFIX, credential="A platform admin's access token (a JWT of the realm `horizon-platform`)"
    )
    app.add_middleware(BodyLimitMiddleware)
    app.add_middleware(RequestContextMiddleware)
    instrument_app(app, telemetry)
    app.include_router(router)
    app.include_router(flags.router)
    app.include_router(support.router)
    app.include_router(tenant_requests.router)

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
