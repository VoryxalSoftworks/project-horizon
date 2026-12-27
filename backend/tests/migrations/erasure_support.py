"""A closed tenant whose waiting period is over, and a copy of everything another tenant has, for the tests of the
erasure (issue #462)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import asyncpg

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
COUNTED = '{"clickhouse": {}, "lake": {}, "identity_provider": {}}'  # what the other stores hold: nothing
REFERENCE = "REQ-1"


async def closed(admin: asyncpg.Connection, tenant: UUID, slug: str, *, days_ago: int = 15) -> UUID:
    """Close the tenant as if `days_ago`. Only an administrator, with the triggers off, can write such a date."""
    closing = uuid4()
    await admin.execute("SET session_replication_role = replica")
    await admin.execute("DELETE FROM tenancy.erasures WHERE tenant_id = $1", tenant)
    await admin.execute("DELETE FROM tenancy.retention_holds WHERE tenant_id = $1", tenant)
    await admin.execute("DELETE FROM tenancy.closings WHERE tenant_id = $1", tenant)
    await admin.execute(
        "INSERT INTO tenancy.closings (tenant_id, id, reference, closed_at, erase_after) "
        "VALUES ($1, $2, $3, now() - make_interval(days => $4), now() - make_interval(days => $4 - 14))",
        tenant,
        closing,
        REFERENCE,
        days_ago,
    )
    await admin.execute("UPDATE tenancy.tenants SET status = 'closing', slug = $2 WHERE id = $1", tenant, slug)
    await admin.execute("SET session_replication_role = origin")
    return closing


async def address_rule(owner: asyncpg.Connection, period: str = "6 months") -> None:
    """Another period than the one of the migration of #498, or that one again after a test dropped it."""
    await owner.execute(
        "CREATE OR REPLACE FUNCTION audit.address_retention() RETURNS interval LANGUAGE sql IMMUTABLE "
        f"AS $$ SELECT interval '{period}' $$"  # noqa: S608 - the tests' own values
    )


async def later(admin: asyncpg.Connection, tenant: UUID, days: int) -> None:
    """Move the tenant's erasure into the past, as if `days` had gone by since."""
    moved = ", ".join(
        f"{at} = {at} - make_interval(days => $2)" for at in ("begun_at", "found_at", "erased_at", "certified_at")
    )
    await admin.execute(f"UPDATE tenancy.erasures SET {moved} WHERE tenant_id = $1", tenant, days)  # noqa: S608


async def rows_of(admin: asyncpg.Connection, tenant: UUID) -> dict[str, list[str]]:
    """Every row of the tenant in every table, as text."""
    tables = await admin.fetch(
        "SELECT c.oid::regclass::text AS name FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition AND n.nspname <> 'information_schema' "
        "AND n.nspname !~ '^pg_' AND EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = c.oid "
        "AND a.attname = 'tenant_id' AND NOT a.attisdropped)"
    )
    found = {
        each["name"]: [
            row["row"]
            for row in await admin.fetch(
                f"SELECT t::text AS row FROM {each['name']} t WHERE tenant_id = $1 ORDER BY 1",  # noqa: S608
                tenant,
            )
        ]
        for each in tables
    }
    found["tenancy.tenants"] = [
        row["row"] for row in await admin.fetch("SELECT t::text AS row FROM tenancy.tenants t WHERE id = $1", tenant)
    ]
    return found


class Bound:
    """A connection of one role that runs each statement in a transaction bound to one tenant."""

    def __init__(self, connection: asyncpg.Connection, tenant: UUID) -> None:
        self.connection, self.tenant = connection, tenant

    async def fetch(self, query: str, *args: Any, isolation: str = "read_committed") -> list[asyncpg.Record]:  # noqa: ANN401
        async with self.connection.transaction(isolation=isolation):
            await self.connection.execute("SELECT set_config('app.tenant_id', $1, true)", str(self.tenant))
            return list(await self.connection.fetch(query, *args))

    async def begin(
        self, closing: UUID, *, slug: str = "acme", reference: str = REFERENCE, clock: str = "now()"
    ) -> None:
        await self.fetch(
            f"SELECT tenancy.begin_erasure($1, $2, $3, $4::jsonb, {clock})", closing, slug, reference, COUNTED
        )

    async def erase(self, size: int = 10000) -> dict[str, int]:
        """Call the function until it finds nothing."""
        gone: dict[str, int] = {}
        while found := await self.fetch("SELECT * FROM tenancy.erase_rows($1, now())", size):
            gone[found[0]["table_name"]] = gone.get(found[0]["table_name"], 0) + found[0]["erased"]
        return gone
