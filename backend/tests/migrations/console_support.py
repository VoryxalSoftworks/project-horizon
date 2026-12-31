"""The admin console on a migrated throwaway database, called by a platform admin (issue #114)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import aclosing, asynccontextmanager
from typing import Any

import httpx
from organizations_support import InMemoryOrganizations, no_key

from horizon.core.clickhouse import ClickHouse
from horizon.core.database import create_database_engine
from horizon.core.db_roles import API, CONSOLE
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy import api as tenancy
from horizon_console.app import create_app
from horizon_console.identity import PLATFORM_ADMIN, PlatformTokenVerifier

ADMIN_ID = "9d1c6f1e-platform-admin"


class _Verified(PlatformTokenVerifier):
    """Answers with a platform admin for every token: test_platform_identity.py covers the real checks."""

    admin_id = ADMIN_ID

    async def _verify(self, authorization: str | None) -> Any:
        return self._caller({"azp": self._client_id, "sub": self.admin_id, **_ROLES})


_ROLES: Mapping[str, Any] = {"resource_access": {"horizon-console": {"roles": [PLATFORM_ADMIN]}}}


@asynccontextmanager
async def work_as(role: str) -> AsyncIterator[UnitOfWork]:
    engine = create_database_engine(load_settings(local_database_role=role))
    try:
        yield UnitOfWork(engine)
    finally:
        await engine.dispose()


@asynccontextmanager
async def console(admin_id: str = ADMIN_ID) -> AsyncIterator[httpx.AsyncClient]:
    settings = load_settings(local_database_role=CONSOLE)
    app = create_app(settings)
    assert settings.support_ch_url is not None
    async with (
        work_as(CONSOLE) as work,
        httpx.AsyncClient() as unused,
        aclosing(ClickHouse(settings.support_ch_url, settings.ch_database)) as numbers,
    ):
        app.state.unit_of_work = work
        app.state.numbers = numbers
        verifier = app.state.token_verifier = _Verified(
            issuer="unused", audience="horizon-console", client_id="horizon-console-web", http=unused
        )
        verifier.admin_id = admin_id
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://console/console/v1") as http:
            yield http


async def make_tenant(slug: str, name: str = "Synthetic") -> TenantContext:
    async with work_as(API) as work:
        tenant = await tenancy.create_tenant(
            work,
            slug=slug,
            name=name,
            actor=Actor.operator("test"),
            organizations=InMemoryOrganizations(),
            create_key=no_key,
        )
    return TenantContext(tenant.id)
