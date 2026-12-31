"""What the admin console's database role reaches (issue #114, ADR-0031): the directory of tenants, their plans and
usage counts, and nothing a tenant has."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

import asyncpg
import pytest
from console_support import console, make_tenant

from horizon.core.db_roles import API, CONSOLE, OWNER, PROVISIONER, RUNTIME_ROLES
from horizon.core.tenant_tables import TENANT_SETTING
from horizon.modules.tenancy.domain.support_access import SINCE

pytestmark = pytest.mark.integration

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]  # the `connect` fixture

READABLE = {
    "tenancy.tenants",
    "tenancy.tenant_requests",
    "tenancy.feature_flags",
    "tenancy.platform_flags",
    "billing.subscriptions",
    "billing.usage_daily",
    "billing.usage_warnings",
}
WRITABLE = {
    "billing.subscriptions",
    "billing.plan_changes",
    "tenancy.platform_flags",
    "tenancy.tenant_requests",
    "audit.events",
}
# Support access: its requests, and views that answer only while a tenant admin allows it (test_support_isolation.py).
SUPPORT = {"tenancy.support_accesses", *(f"support.{view}" for view in SINCE)}


def test_the_role_reads_only_what_is_declared(migrated: str, connect: Connect) -> None:
    """Asked of the server for every table there is, so a grant to PUBLIC or on a new table shows too."""

    async def scenario() -> tuple[set[str], set[str], set[str]]:
        connection = await connect(CONSOLE, migrated)
        try:
            tables = await connection.fetch(
                """SELECT n.nspname || '.' || c.relname AS name,
                          has_table_privilege(c.oid, 'SELECT') OR has_any_column_privilege(c.oid, 'SELECT') AS reads,
                          has_table_privilege(c.oid, 'INSERT') OR has_any_column_privilege(c.oid, 'INSERT')
                          OR has_table_privilege(c.oid, 'UPDATE') OR has_any_column_privilege(c.oid, 'UPDATE')
                          OR has_table_privilege(c.oid, 'DELETE') OR has_table_privilege(c.oid, 'TRUNCATE') AS writes
                   FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                   WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND n.nspname <> 'information_schema'
                     AND n.nspname NOT LIKE 'pg\\_%'"""
            )
            every = {row["name"] for row in tables}
            return every, {r["name"] for r in tables if r["reads"]}, {r["name"] for r in tables if r["writes"]}
        finally:
            await connection.close()

    every, reads, writes = asyncio.run(scenario())

    assert len(every) > 50  # it looked at the whole schema
    assert reads == READABLE | SUPPORT
    assert writes == WRITABLE | {"tenancy.support_accesses"}


def test_no_policy_but_the_directorys_and_the_requests_shows_more_than_the_bound_tenant(
    migrated: str, connect: Connect
) -> None:
    async def scenario() -> list[tuple[str, ...]]:
        owner = await connect(OWNER, migrated)
        try:
            rows = await owner.fetch(
                """SELECT schemaname || '.' || tablename AS name, policyname, cmd, roles::text[] AS roles, qual
                   FROM pg_policies  -- a restrictive one only narrows
                   WHERE permissive = 'PERMISSIVE' AND (qual IS NULL OR position('app.tenant_id' IN qual) = 0)
                   ORDER BY tablename, policyname"""
            )
            return [(r["name"], r["policyname"], r["cmd"], *r["roles"], r["qual"]) for r in rows]
        finally:
            await owner.close()

    requests = "tenancy.tenant_requests"  # no tenant's table: who asked for one (issue #550)
    of_the_person = "(person_id = NULLIF(current_setting('app.supplier_person'::text, true), ''::text))"
    assert asyncio.run(scenario()) == [
        ("suppliers.directory", "of_the_person", "SELECT", OWNER, of_the_person),  # test_supplier_isolation.py
        (requests, "console_asks", "INSERT", CONSOLE, None),
        (requests, "console_reads", "SELECT", CONSOLE, "true"),
        (requests, "provisioner_forgets", "DELETE", PROVISIONER, "(ended_at < (now() - '90 days'::interval))"),
        (requests, "provisioner_reads", "SELECT", PROVISIONER, "true"),
        (requests, "provisioner_writes", "UPDATE", PROVISIONER, "(ended_at IS NULL)"),
        ("tenancy.tenants", "console_directory", "SELECT", CONSOLE, "true"),
    ]


def test_only_the_console_lists_tenants(migrated: str, connect: Connect) -> None:
    async def scenario() -> dict[str, int]:
        await make_tenant("acme")
        await make_tenant("globex")
        seen: dict[str, int] = {}
        for role in RUNTIME_ROLES:
            connection = await connect(role, migrated)
            try:
                seen[role] = int(await connection.fetchval("SELECT count(id) FROM tenancy.tenants"))
            except asyncpg.InsufficientPrivilegeError:
                seen[role] = 0
            finally:
                await connection.close()
        return seen

    assert asyncio.run(scenario()) == {role: 2 if role == CONSOLE else 0 for role in RUNTIME_ROLES}


def test_the_console_changes_no_tenant(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        acme = await make_tenant("acme")
        connection = await connect(CONSOLE, migrated)
        try:
            await connection.execute(f"SET {TENANT_SETTING} = '{acme.tenant_id}'")
            for statement in (
                "UPDATE tenancy.tenants SET status = 'suspended'",
                "DELETE FROM tenancy.tenants",
                "INSERT INTO tenancy.tenants (id, slug, name) VALUES (gen_random_uuid(), 'rogue', 'Rogue')",
                "SELECT count(*) FROM audit.events",
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await connection.execute(statement)
        finally:
            await connection.close()

    asyncio.run(scenario())


def test_a_change_reaches_only_the_tenant_named(migrated: str, connect: Connect) -> None:
    body = {"plan": "enterprise", "active_series_limit": 9, "planner_seats_limit": None}

    async def plans_and_events(tenant: UUID) -> tuple[list[str], int]:
        api = await connect(API, migrated)
        try:
            await api.execute(f"SET {TENANT_SETTING} = '{tenant}'")
            plans = [row["plan"] for row in await api.fetch("SELECT plan FROM billing.subscriptions")]
            query = "SELECT count(*) FROM audit.events WHERE action = 'subscription.changed'"
            return plans, int(await api.fetchval(query))
        finally:
            await api.close()

    async def scenario() -> list[tuple[list[str], int]]:
        acme, globex = await make_tenant("acme"), await make_tenant("globex")
        async with console() as http:
            answer = await http.put(f"/tenants/{acme.tenant_id}/plan", json=body, headers={"If-Match": '"none"'})
            assert answer.status_code == 200
            assert (await http.get(f"/tenants/{globex.tenant_id}")).json()["plan"] is None
        connection = await connect(CONSOLE, migrated)
        try:  # and the database refuses it, whatever the code does: bound to one tenant, writing for another
            await connection.execute(f"SET {TENANT_SETTING} = '{acme.tenant_id}'")
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
                await connection.execute(
                    "INSERT INTO billing.subscriptions (tenant_id, plan) VALUES ($1, 'essencial')", globex.tenant_id
                )
        finally:
            await connection.close()
        return [await plans_and_events(acme.tenant_id), await plans_and_events(globex.tenant_id)]

    assert asyncio.run(scenario()) == [(["enterprise"], 1), ([], 0)]
