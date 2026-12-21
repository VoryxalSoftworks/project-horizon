"""Tenants, the unit of work and fail-closed access, as the API role on a migrated throwaway database of the
local stack (issue #9). Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from horizon.core.database import create_database_engine
from horizon.core.db_roles import ADMIN, API, OWNER
from horizon.core.ids import uuid7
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
            created = await tenancy.create_tenant(work, slug="acme", name="  Acme Foods ", actor=ACTOR)
            return created, await tenancy.get_tenant(work, TenantContext(created.id))

    created, read = asyncio.run(scenario())
    assert read == created
    assert (created.slug, created.name, created.status) == ("acme", "Acme Foods", "active")
    assert created.id.version == 7


def test_a_tenant_sees_only_its_own_row(migrated: str) -> None:
    async def scenario() -> tuple[list[UUID], UUID]:
        async with unit_of_work() as work:
            acme = await tenancy.create_tenant(work, slug="acme", name="Acme", actor=ACTOR)
            await tenancy.create_tenant(work, slug="globex", name="Globex", actor=ACTOR)
            async with work.transaction(TenantContext(acme.id)) as connection:
                return list((await connection.execute(select(tenants.c.id))).scalars()), acme.id

    visible, acme_id = asyncio.run(scenario())
    assert visible == [acme_id]


def test_another_tenants_id_is_not_found(migrated: str) -> None:
    async def scenario() -> None:
        async with unit_of_work() as work:
            await tenancy.create_tenant(work, slug="acme", name="Acme", actor=ACTOR)
            await tenancy.get_tenant(work, TenantContext(uuid7()))

    with pytest.raises(tenancy.TenantNotFound):
        asyncio.run(scenario())


def test_a_taken_slug_is_refused(migrated: str) -> None:
    async def scenario() -> None:
        async with unit_of_work() as work:
            await tenancy.create_tenant(work, slug="acme", name="Acme", actor=ACTOR)
            await tenancy.create_tenant(work, slug="acme", name="Acme again", actor=ACTOR)

    with pytest.raises(tenancy.TenantSlugTaken):
        asyncio.run(scenario())


def test_a_query_without_tenant_context_fails_closed(migrated: str, connect: Connect) -> None:
    """A connection that skips the unit of work reads nothing and writes nothing."""

    async def scenario() -> int:
        async with unit_of_work() as work:
            await tenancy.create_tenant(work, slug="acme", name="Acme", actor=ACTOR)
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
            acme = await tenancy.create_tenant(work, slug="acme", name="Acme", actor=ACTOR)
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
            acme = await tenancy.create_tenant(work, slug="acme", name="Acme", actor=ACTOR)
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


def test_the_tenants_table_is_isolated_by_its_own_id(migrated: str, connect: Connect) -> None:
    async def scenario() -> asyncpg.Record:
        connection = await connect(OWNER, migrated)
        try:
            return await connection.fetchrow(
                """
                SELECT c.relrowsecurity, c.relforcerowsecurity, p.polpermissive, p.polcmd, p.polroles,
                       pg_get_expr(p.polqual, p.polrelid) AS qual, pg_get_expr(p.polwithcheck, p.polrelid) AS checks,
                       (SELECT count(*) FROM pg_policy WHERE polrelid = c.oid) AS policies
                FROM pg_class c JOIN pg_policy p ON p.polrelid = c.oid
                WHERE c.oid = 'tenancy.tenants'::regclass
                """
            )
        finally:
            await connection.close()

    row = asyncio.run(scenario())
    expected = "(id = (NULLIF(current_setting('app.tenant_id'::text, true), ''::text))::uuid)"
    assert row["relrowsecurity"] and row["relforcerowsecurity"]
    assert (row["polpermissive"], row["polcmd"], list(row["polroles"]), row["policies"]) == (True, b"*", [0], 1)
    assert row["qual"] == row["checks"] == expected


def test_the_admin_command_creates_a_tenant(
    migrated: str, clickhouse_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert admin.main(["create-tenant", "--slug", "acme", "--name", "Acme Foods"]) == 0
    assert "tenant created:" in (out := capsys.readouterr().out) and "ClickHouse users created" in out
    assert admin.main(["create-tenant", "--slug", "acme", "--name", "Acme Foods"]) == 1
    assert "tenant_slug_taken" in capsys.readouterr().err
    assert admin.main(["create-tenant", "--slug", "Not A Slug", "--name", "Acme Foods"]) == 1
    assert "invalid_slug" in capsys.readouterr().err
