"""The supplier portal's database, straight in SQL (issue #145, ADR-0036): tenants with suppliers, people and copies,
and what somebody could do who took the portal over and does not use its code."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from uuid import UUID, uuid4

import asyncpg

from horizon.core.db_roles import ADMIN, API, IDENTITY, SUPPLIER, WORKER
from horizon.core.tenant_tables import PERSON_SETTING, TENANT_SETTING

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
# Every function that answers rows of a supplier, called for each copy that there is ($1): one added later fails
# `test_the_role_reaches_no_table` until it is known there, and is attacked once it is here.
READS = {
    "copies": "supplier_portal.copies()",
    "copy_lines": "unnest($1::uuid[]) AS every(copy) CROSS JOIN LATERAL supplier_portal.copy_lines(every.copy, 0, 200)",
}
NEW_SHARE = (
    "INSERT INTO suppliers.shares (tenant_id, id, supplier_id, name, scope, by_location, periods, lines, created_by) "
    "VALUES ($1, $2, $3, 'Synthetic share', 'default', false, 4, 1, 'a-planner')"
)
NEW_COPY = (
    "INSERT INTO suppliers.copies (tenant_id, id, share_id, supplier_id, share_revision, name, by_location, "
    "plan_version_id, plan_published_at, edits_seq, requested_by) "
    "VALUES ($1, $2, $3, $4, 1, 'Synthetic share', false, gen_random_uuid(), now(), 0, 'a-planner')"
)
NEW_LINE = (
    "INSERT INTO suppliers.copy_lines (tenant_id, copy_id, place, item_code, quantities) "
    "VALUES ($1, $2, 1, $3, '{1,2,3,4}')"
)
READY = (
    "UPDATE suppliers.copies SET status = 'ready', starts = '{2027-01-04,2027-01-11}', lines = 1, missing = '{}', "
    "missing_locations = '{}' "
    "WHERE id = $1"
)
SEND = "UPDATE suppliers.copies SET status = 'open', sent_by = 'a-planner' WHERE id = $1"


@dataclass
class Supplier:
    """One supplier of a tenant, with a person who accepted and a copy that they may read."""

    tenant: UUID
    id: UUID
    person: str  # the account
    access: UUID
    share: UUID
    copy: UUID = field(default_factory=uuid4)


class Work:
    """Statements as the product's own roles, each in a transaction of a tenant."""

    def __init__(self, connect: Connect, database: str) -> None:
        self.connect = connect
        self.database = database

    async def run(self, role: str, tenant: UUID, sql: str, *args: object, person: str = "") -> str:
        connection = await self.connect(role, self.database)
        try:
            async with connection.transaction():
                await connection.execute(f"SELECT set_config('{TENANT_SETTING}', $1, true)", str(tenant))
                await connection.execute(f"SELECT set_config('{PERSON_SETTING}', $1, true)", person)
                return str(await connection.execute(sql, *args))
        finally:
            await connection.close()

    async def value(self, role: str, tenant: UUID, sql: str, *args: object) -> object:
        connection = await self.connect(role, self.database)
        try:
            async with connection.transaction():
                await connection.execute(f"SELECT set_config('{TENANT_SETTING}', $1, true)", str(tenant))
                return await connection.fetchval(sql, *args)
        finally:
            await connection.close()

    async def admin(self, sql: str, *args: object) -> str:
        """As the administrator with no trigger: only to move things into the past, or to close a tenant."""
        connection = await self.connect(ADMIN, self.database)
        try:
            await connection.execute("SET session_replication_role = replica")
            return str(await connection.execute(sql, *args))
        finally:
            await connection.close()

    async def supplier(self, tenant: UUID) -> UUID:
        supplier = uuid4()
        await self.run(
            API,
            tenant,
            "INSERT INTO suppliers.suppliers (tenant_id, id, code, name, created_by) "
            "VALUES ($1, $2, $3, 'Synthetic supplier', 'an-admin')",
            tenant,
            supplier,
            f"S-{supplier.hex[:8]}",
        )
        return supplier

    async def invite(self, tenant: UUID, supplier: UUID, person: str) -> UUID:
        access = uuid4()
        await self.run(
            API,
            tenant,
            "INSERT INTO suppliers.people (tenant_id, id, supplier_id, email, locale, invited_by) "
            "VALUES ($1, $2, $3, $4, 'pt-BR', 'an-admin')",
            tenant,
            access,
            supplier,
            f"{access.hex}@supplier.example",
        )
        await self.run(IDENTITY, tenant, "UPDATE suppliers.people SET person_id = $2 WHERE id = $1", access, person)
        return access

    async def accept(self, tenant: UUID, person: str) -> None:
        await self.run(SUPPLIER, tenant, "SELECT supplier_portal.accept()", person=person)

    async def share(self, tenant: UUID, supplier: UUID) -> UUID:
        share = uuid4()
        await self.run(API, tenant, NEW_SHARE, tenant, share, supplier)
        return share

    async def prepare(self, tenant: UUID, supplier: UUID, share: UUID, item: str) -> UUID:
        """A copy that the worker still writes."""
        copy = uuid4()
        await self.run(API, tenant, NEW_COPY, tenant, copy, share, supplier)
        await self.run(WORKER, tenant, NEW_LINE, tenant, copy, item)
        return copy

    async def send(self, tenant: UUID, copy: UUID) -> None:
        assert await self.run(WORKER, tenant, READY, copy) == "UPDATE 1"
        assert await self.run(API, tenant, SEND, copy) == "UPDATE 1"

    async def reading(self, tenant: UUID, person: str, item: str) -> Supplier:
        """A supplier whose person reads one copy, with one line of `item`."""
        supplier = await self.supplier(tenant)
        access = await self.invite(tenant, supplier, person)
        await self.accept(tenant, person)
        share = await self.share(tenant, supplier)
        copy = await self.prepare(tenant, supplier, share, item)
        await self.send(tenant, copy)
        return Supplier(tenant, supplier, person, access, share, copy)

    async def older(self, access: UUID, by: timedelta) -> None:
        """Move an access into the past, as if the time had gone by."""
        done = await self.admin(
            "UPDATE suppliers.people SET invited_at = invited_at - $2::interval, answer_by = answer_by - $2::interval, "
            "accepted_at = accepted_at - $2::interval, ends_at = ends_at - $2::interval WHERE id = $1",
            access,
            by,
        )
        assert done == "UPDATE 1"


class Attacker:
    """The portal's database credentials, and nothing of its code."""

    def __init__(self, connection: asyncpg.Connection) -> None:
        self.connection = connection

    async def bind(self, tenant: UUID | None, person: str | None) -> None:
        await self.connection.execute(f"SELECT set_config('{TENANT_SETTING}', $1, true)", str(tenant or ""))
        await self.connection.execute(f"SELECT set_config('{PERSON_SETTING}', $1, true)", person or "")

    async def look(
        self, tenant: UUID | None, person: str | None, copies: list[UUID], isolation: str = "read_committed"
    ) -> dict[str, int]:
        """How many rows each function answers, asked for all of these copies."""
        found = {}
        for name, source in READS.items():
            async with self.connection.transaction(isolation=isolation):  # type: ignore[arg-type]
                await self.bind(tenant, person)
                sql = f"SELECT count(*) FROM {source}"  # noqa: S608 - the constants above
                found[name] = int(await self.connection.fetchval(sql, *([copies] if "$1" in source else [])))
        return found

    async def call(self, tenant: UUID | None, person: str | None, sql: str, *args: object) -> list[asyncpg.Record]:
        async with self.connection.transaction():
            await self.bind(tenant, person)
            return list(await self.connection.fetch(sql, *args))


@asynccontextmanager
async def attacker(connect: Connect, database: str) -> AsyncIterator[Attacker]:
    connection = await connect(SUPPLIER, database)
    try:
        yield Attacker(connection)
    finally:
        await connection.close()
