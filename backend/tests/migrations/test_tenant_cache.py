"""The tenant record through the tenant cache, on a migrated throwaway database and the local Valkey."""

from __future__ import annotations

import asyncio
import hashlib
from typing import Any
from uuid import UUID

import pytest
from organizations_support import InMemoryOrganizations, no_key
from redis.asyncio import Redis
from test_tenancy import unit_of_work

from horizon.core.cache import TenantCache
from horizon.core.ids import uuid7
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application import tenants as application
from horizon.modules.tenancy.application.tenants import TENANT
from horizon.modules.tenancy.infrastructure.tenants_table import select_tenant

ACTOR = audit.Actor.operator("test")
pytestmark = pytest.mark.integration


@pytest.fixture
def selects(monkeypatch: pytest.MonkeyPatch) -> list[UUID]:
    """The tenant ids read from the database."""
    seen: list[UUID] = []
    real = select_tenant

    async def counting(connection: Any, tenant_id: UUID) -> Any:
        seen.append(tenant_id)
        return await real(connection, tenant_id)

    monkeypatch.setattr(application, "select_tenant", counting)
    return seen


def cache_client() -> Redis:
    return Redis.from_url(load_settings().cache_url.get_secret_value())  # type: ignore[union-attr]


def test_the_tenant_record_is_cached_until_invalidated(migrated: str, selects: list[UUID]) -> None:
    async def scenario() -> list[tenancy.Tenant]:
        client = cache_client()
        cache = TenantCache(client)
        try:
            await cache.warm_up()  # as the API does at start
            async with unit_of_work() as work:
                created = await tenancy.create_tenant(
                    work,
                    slug="acme",
                    name="Acme",
                    actor=ACTOR,
                    organizations=InMemoryOrganizations(),
                    create_key=no_key,
                )
                context = TenantContext(created.id)
                reads = [await tenancy.get_tenant(work, context, cache) for _ in range(3)]
                await cache.invalidate(TENANT, context)  # what a change to the record does after commit
                reads.append(await tenancy.get_tenant(work, context, cache))
                return [created, *reads]
        finally:
            await client.aclose()

    created, *reads = asyncio.run(scenario())
    assert reads == [created] * 4
    assert len(selects) == 2  # the first read and the one after invalidation; the others were hits


def test_a_missing_tenant_is_not_cached(migrated: str, selects: list[UUID]) -> None:
    missing = TenantContext(uuid7())

    async def scenario() -> int:
        client = cache_client()
        cache = TenantCache(client)
        try:
            await cache.warm_up()
            async with unit_of_work() as work:
                for _ in range(2):
                    with pytest.raises(tenancy.TenantNotFound):
                        await tenancy.get_tenant(work, missing, cache)
            prefix = f"t:{{{missing.tenant_id}}}:c:tenancy.tenant:"
            generation = (await client.get(prefix + "gen")).decode()
            no_parts = hashlib.sha256(b"[]").hexdigest()[:40]
            return int(await client.exists(f"{prefix}{generation}:{no_parts}"))
        finally:
            await client.aclose()

    values = asyncio.run(scenario())
    assert len(selects) == 2  # asked the database both times
    assert values == 0  # no value stored, only the generation
