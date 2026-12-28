"""Tenants, the unit of work and fail-closed access, as the API role on a migrated throwaway database of the
local stack (issue #9). Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg
import httpx
import pytest
from organizations_support import InMemoryOrganizations, no_key
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN, API, OWNER
from horizon.core.ids import uuid7
from horizon.core.platform.key_service import KeyServiceError
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.tenant_tables import TENANT_SETTING
from horizon.core.unit_of_work import UnitOfWork
from horizon.entrypoints import admin
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.infrastructure.tenants_table import tenants

ACTOR = audit.Actor.operator("test")
pytestmark = pytest.mark.integration

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]  # the `connect` fixture


@asynccontextmanager
async def unit_of_work(**settings: str) -> AsyncIterator[UnitOfWork]:
    """A unit of work as the API, on the database `migrated` selected, with one pooled connection."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        for name, value in {"pg_pool_size": "1", "pg_pool_max_overflow": "0", **settings}.items():
            monkeypatch.setenv(f"HORIZON_{name.upper()}", value)
        engine = create_database_engine(load_settings())
    try:
        yield UnitOfWork(engine)
    finally:
        await engine.dispose()


def test_a_tenant_is_created_and_read_in_its_own_context(migrated: str) -> None:
    async def scenario() -> tuple[tenancy.Tenant, tenancy.Tenant]:
        async with unit_of_work() as work:
            created = await tenancy.create_tenant(
                work,
                slug="acme",
                name="  Acme Foods ",
                actor=ACTOR,
                organizations=InMemoryOrganizations(),
                create_key=no_key,
            )
            return created, await tenancy.get_tenant(work, TenantContext(created.id))

    created, read = asyncio.run(scenario())
    assert read == created
    assert (created.slug, created.name, created.status) == ("acme", "Acme Foods", "active")
    assert created.id.version == 7


def test_a_tenant_sees_only_its_own_row(migrated: str) -> None:
    async def scenario() -> tuple[list[UUID], UUID]:
        async with unit_of_work() as work:
            acme = await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=InMemoryOrganizations(), create_key=no_key
            )
            await tenancy.create_tenant(
                work,
                slug="globex",
                name="Globex",
                actor=ACTOR,
                organizations=InMemoryOrganizations(),
                create_key=no_key,
            )
            async with work.transaction(TenantContext(acme.id)) as connection:
                return list((await connection.execute(select(tenants.c.id))).scalars()), acme.id

    visible, acme_id = asyncio.run(scenario())
    assert visible == [acme_id]


def test_another_tenants_id_is_not_found(migrated: str) -> None:
    async def scenario() -> None:
        async with unit_of_work() as work:
            await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=InMemoryOrganizations(), create_key=no_key
            )
            await tenancy.get_tenant(work, TenantContext(uuid7()))

    with pytest.raises(tenancy.TenantNotFound):
        asyncio.run(scenario())


def test_a_taken_slug_is_refused(migrated: str) -> None:
    async def scenario() -> None:
        async with unit_of_work() as work:
            await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=InMemoryOrganizations(), create_key=no_key
            )
            await tenancy.create_tenant(
                work,
                slug="acme",
                name="Acme again",
                actor=ACTOR,
                organizations=InMemoryOrganizations(),
                create_key=no_key,
            )

    with pytest.raises(tenancy.TenantSlugTaken):
        asyncio.run(scenario())


def test_a_query_without_tenant_context_fails_closed(migrated: str, connect: Connect) -> None:
    """A connection that skips the unit of work reads nothing and writes nothing."""

    async def scenario() -> int:
        async with unit_of_work() as work:
            await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=InMemoryOrganizations(), create_key=no_key
            )
        connection = await connect(API, migrated)
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
                await connection.execute(
                    "INSERT INTO tenancy.tenants (id, slug, name) VALUES ($1, 'rogue', 'Rogue')", uuid7()
                )
            return int(await connection.fetchval("SELECT count(*) FROM tenancy.tenants"))
        finally:
            await connection.close()

    assert asyncio.run(scenario()) == 0


def test_the_tenant_ends_with_the_transaction_on_a_pooled_connection(migrated: str) -> None:
    async def scenario() -> list[str | None]:
        seen = []
        async with unit_of_work() as work:
            acme = await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=InMemoryOrganizations(), create_key=no_key
            )
            async with work.transaction(TenantContext(acme.id)):
                pass
            async with work.engine.connect() as connection:  # the same, only connection of the pool
                seen.append(await connection.scalar(select(func.current_setting(TENANT_SETTING, True))))
            with pytest.raises(RuntimeError):
                async with work.transaction(TenantContext(acme.id)):
                    raise RuntimeError("the work failed")
            async with work.engine.connect() as connection:
                seen.append(await connection.scalar(select(func.current_setting(TENANT_SETTING, True))))
        return seen

    assert asyncio.run(scenario()) == ["", ""]


def test_a_connection_the_server_closed_is_replaced_without_a_failure(migrated: str, connect: Connect) -> None:
    """After a restart or failover the pool hands out a working connection, without a ping per checkout."""

    async def scenario() -> list[UUID]:
        async with unit_of_work() as work:
            acme = await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=InMemoryOrganizations(), create_key=no_key
            )
            async with work.engine.connect() as connection:  # the pool's only connection
                pid = await connection.scalar(text("SELECT pg_backend_pid()"))
            admin_connection = await connect(ADMIN, migrated)  # only a superuser may end another role's backend
            try:
                await admin_connection.execute("SELECT pg_terminate_backend($1)", pid)
            finally:
                await admin_connection.close()
            await asyncio.sleep(0.2)  # the driver reads the server's goodbye
            async with work.transaction(TenantContext(acme.id)) as connection:
                return list((await connection.execute(select(tenants.c.id))).scalars())

    assert len(asyncio.run(scenario())) == 1


def test_every_connection_has_the_server_timeouts(migrated: str) -> None:
    async def scenario() -> tuple[str | None, str | None]:
        async with unit_of_work() as work, work.engine.connect() as connection:
            return (
                await connection.scalar(text("SHOW statement_timeout")),
                await connection.scalar(text("SHOW idle_in_transaction_session_timeout")),
            )

    assert asyncio.run(scenario()) == ("30s", "1min")


def test_a_long_query_is_cancelled_by_the_statement_timeout(migrated: str) -> None:
    async def scenario() -> None:
        async with unit_of_work(pg_statement_timeout_ms="100") as work, work.engine.connect() as connection:
            await connection.execute(text("SELECT pg_sleep(2)"))

    with pytest.raises(DBAPIError, match="statement timeout"):
        asyncio.run(scenario())


async def tenant_rows(work: UnitOfWork, tenant_id: UUID) -> int:
    async with work.transaction(TenantContext(tenant_id)) as connection:
        return int(await connection.scalar(select(func.count()).select_from(tenants)) or 0)


def test_a_retry_after_the_organization_was_made_completes_the_tenant(migrated: str) -> None:
    # A creation that failed after its organization: the organization holds the tenant id, the row is missing.
    organizations = InMemoryOrganizations()
    made_before = uuid7()
    organizations.by_alias["acme"] = tenancy.Organization("org-1", "acme", made_before)

    async def scenario() -> tuple[tenancy.Tenant, int]:
        async with unit_of_work() as work:
            tenant = await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )
            return tenant, await tenant_rows(work, made_before)

    tenant, rows = asyncio.run(scenario())
    assert (tenant.id, tenant.slug, rows) == (made_before, "acme", 1)
    assert organizations.by_alias["acme"].id == "org-1"  # the organization is kept, not made again


def test_a_retry_of_a_created_tenant_returns_it(migrated: str) -> None:
    organizations = InMemoryOrganizations()

    async def scenario() -> tuple[tenancy.Tenant, tenancy.Tenant, int]:
        async with unit_of_work() as work:
            first = await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )
            again = await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )
            return first, again, await tenant_rows(work, first.id)

    first, again, rows = asyncio.run(scenario())
    assert (again, rows) == (first, 1)
    assert organizations.by_alias["acme"].tenant_id == first.id


def test_the_slug_of_a_tenant_with_another_name_is_taken_and_its_organization_kept(migrated: str) -> None:
    organizations = InMemoryOrganizations()

    async def scenario() -> None:
        async with unit_of_work() as work:
            await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )
            await tenancy.create_tenant(
                work, slug="acme", name="Other", actor=ACTOR, organizations=organizations, create_key=no_key
            )

    with pytest.raises(tenancy.TenantSlugTaken, match="exists with another name"):
        asyncio.run(scenario())
    assert "acme" in organizations.by_alias and organizations.deleted == []


def test_an_organization_that_names_no_tenant_is_refused(migrated: str) -> None:
    organizations = InMemoryOrganizations()
    organizations.by_alias["acme"] = tenancy.Organization("org-1", "acme", None)

    async def scenario() -> None:
        async with unit_of_work() as work:
            await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )

    with pytest.raises(tenancy.OrganizationConflict):
        asyncio.run(scenario())
    assert organizations.deleted == []


def test_an_organization_that_names_another_slugs_tenant_is_refused(migrated: str) -> None:
    organizations = InMemoryOrganizations()

    async def scenario() -> None:
        async with unit_of_work() as work:
            globex = await tenancy.create_tenant(
                work, slug="globex", name="Globex", actor=ACTOR, organizations=organizations, create_key=no_key
            )
            organizations.by_alias["acme"] = tenancy.Organization("org-2", "acme", globex.id)
            await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )

    with pytest.raises(tenancy.OrganizationConflict):
        asyncio.run(scenario())
    assert organizations.deleted == []


def test_a_slug_taken_without_an_organization_undoes_the_one_this_call_made(migrated: str) -> None:
    # A tenant made before organizations existed: its slug has no organization yet.
    earlier, now = InMemoryOrganizations(), InMemoryOrganizations()

    async def scenario() -> None:
        async with unit_of_work() as work:
            await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=earlier, create_key=no_key
            )
            await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=now, create_key=no_key
            )

    with pytest.raises(tenancy.TenantSlugTaken):
        asyncio.run(scenario())
    assert (now.by_alias, now.deleted) == ({}, ["acme"])


class RefusingDelete(InMemoryOrganizations):
    async def delete(self, organization_id: str) -> None:
        raise tenancy.IdentityProviderRefused("the identity provider's admin API refused DELETE with 403")


def test_a_failed_undo_still_reports_the_taken_slug(migrated: str) -> None:
    earlier, now = InMemoryOrganizations(), RefusingDelete()

    async def scenario() -> None:
        async with unit_of_work() as work:
            await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=earlier, create_key=no_key
            )
            await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=now, create_key=no_key
            )

    with pytest.raises(tenancy.TenantSlugTaken):
        asyncio.run(scenario())
    assert "acme" in now.by_alias  # left, and logged


class Keys:
    """Records the tenants a key was asked for; fails while `down`."""

    def __init__(self, *, down: bool = False) -> None:
        self.down = down
        self.asked: list[UUID] = []

    async def create(self, tenant_id: UUID) -> None:
        self.asked.append(tenant_id)
        if self.down:
            raise KeyServiceError("KMS could not create the tenant's key: ThrottlingException")


def test_a_tenant_exists_only_once_its_key_does(migrated: str) -> None:
    organizations, keys = InMemoryOrganizations(), Keys(down=True)

    async def scenario() -> tuple[int, tenancy.Tenant, int]:
        async with unit_of_work() as work:

            async def create() -> tenancy.Tenant:
                return await tenancy.create_tenant(
                    work, slug="acme", name="Acme", actor=ACTOR, organizations=organizations, create_key=keys.create
                )

            with pytest.raises(KeyServiceError):
                await create()
            before = await tenant_rows(work, keys.asked[0])
            keys.down = False
            made = await create()  # the same command again
            return before, made, await tenant_rows(work, made.id)

    before, made, after = asyncio.run(scenario())
    assert (before, after) == (0, 1)
    assert keys.asked == [made.id, made.id]  # the retry is the same tenant's


def test_creating_a_tenant_again_makes_the_key_it_lacks(migrated: str) -> None:
    organizations, keys = InMemoryOrganizations(), Keys()

    async def scenario() -> tuple[tenancy.Tenant, tenancy.Tenant]:
        async with unit_of_work() as work:
            earlier = await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
            )
            again = await tenancy.create_tenant(
                work, slug="acme", name="Acme", actor=ACTOR, organizations=organizations, create_key=keys.create
            )
            return earlier, again

    earlier, again = asyncio.run(scenario())
    assert again == earlier and keys.asked == [earlier.id]


def test_a_taken_slug_makes_no_key(migrated: str) -> None:
    earlier, now, keys = InMemoryOrganizations(), InMemoryOrganizations(), Keys()

    async def scenario() -> None:
        async with unit_of_work() as work:
            for organizations, create_key in ((earlier, no_key), (now, keys.create)):
                await tenancy.create_tenant(
                    work, slug="acme", name="Acme", actor=ACTOR, organizations=organizations, create_key=create_key
                )

    with pytest.raises(tenancy.TenantSlugTaken):
        asyncio.run(scenario())
    assert keys.asked == []


def test_concurrent_creations_of_one_slug_make_one_tenant(migrated: str) -> None:
    organizations = InMemoryOrganizations()

    async def scenario() -> tuple[list[tenancy.Tenant], int]:
        async with unit_of_work(pg_pool_size="2") as work:
            made = await asyncio.gather(
                *(
                    tenancy.create_tenant(
                        work, slug="acme", name="Acme", actor=ACTOR, organizations=organizations, create_key=no_key
                    )
                    for _ in range(2)
                )
            )
            return list(made), await tenant_rows(work, made[0].id)

    made, rows = asyncio.run(scenario())
    assert made[0] == made[1] and rows == 1
    assert len(organizations.by_alias) == 1


def test_the_tenants_table_is_isolated_by_its_own_id(migrated: str, connect: Connect) -> None:
    async def scenario() -> asyncpg.Record:
        connection = await connect(OWNER, migrated)
        try:
            return await connection.fetchrow(
                """
                SELECT c.relrowsecurity, c.relforcerowsecurity, p.polpermissive, p.polcmd, p.polroles,
                       pg_get_expr(p.polqual, p.polrelid) AS qual, pg_get_expr(p.polwithcheck, p.polrelid) AS checks,
                       (SELECT array_agg(polname::text ORDER BY polname) FROM pg_policy WHERE polrelid = c.oid)
                       AS policies
                FROM pg_class c JOIN pg_policy p ON p.polrelid = c.oid
                WHERE c.oid = 'tenancy.tenants'::regclass AND p.polname = 'tenant_isolation'
                """
            )
        finally:
            await connection.close()

    row = asyncio.run(scenario())
    expected = "(id = (NULLIF(current_setting('app.tenant_id'::text, true), ''::text))::uuid)"
    assert row["relrowsecurity"] and row["relforcerowsecurity"]
    assert (row["polpermissive"], row["polcmd"], list(row["polroles"])) == (True, b"*", [0])
    assert row["policies"] == ["console_directory", "tenant_isolation"]  # the first is test_console_isolation.py's
    assert row["qual"] == row["checks"] == expected


def test_the_admin_command_creates_a_tenant(
    migrated: str, clickhouse_database: str, local_keycloak: None, capsys: pytest.CaptureFixture[str]
) -> None:
    slug = f"t-{secrets.token_hex(5)}"  # the local Keycloak keeps organizations between runs
    try:
        assert admin.main(["create-tenant", "--slug", slug, "--name", "Acme Foods"]) == 0
        assert "tenant created:" in (out := capsys.readouterr().out) and "ClickHouse users created" in out
        assert admin.main(["create-tenant", "--slug", slug, "--name", "Another company"]) == 1
        assert "tenant_slug_taken" in capsys.readouterr().err
    finally:
        asyncio.run(_delete_organization(slug))
    assert admin.main(["create-tenant", "--slug", "Not A Slug", "--name", "Acme Foods"]) == 1
    assert "invalid_slug" in capsys.readouterr().err


async def _delete_organization(slug: str) -> None:
    async with httpx.AsyncClient(timeout=10) as http:
        organizations = tenancy.KeycloakOrganizations.from_settings(load_settings(), http)
        found = await organizations.find(slug)
        if found is not None:
            await organizations.delete(found.id)
