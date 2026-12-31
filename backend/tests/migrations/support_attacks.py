"""Support access written straight in SQL, as the roles that may (issue #551, ADR-0034): what somebody could do who took
the console over and does not use its code."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import UUID, uuid4

import asyncpg

from horizon.core.db_roles import ADMIN, API, CONSOLE
from horizon.core.tenant_tables import TENANT_SETTING
from horizon.modules.tenancy.domain.support_access import LIST_VERSION

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
SUPPORT_SETTING = "app.support_read"
ADA, BOB = "ada-of-the-platform", "bob-of-the-platform"  # two platform admins
TENANT_ADMIN = "an-admin-of-the-tenant"
VIEWS = (
    "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'support' AND c.relkind IN ('v', 'm', 'r', 'p', 'f') ORDER BY 1"
)

# One row for each view, of the tenant `$1`. A view added later fails `rows_of` until it has a row here.
ROWS = (
    "INSERT INTO forecasting.runs (tenant_id, id, scope, snapshot_id, as_of, horizon, configuration, "
    "configuration_sha256, code_version) "
    "VALUES ($1, gen_random_uuid(), 'default', gen_random_uuid(), '2026-12-01', 4, '{}', repeat('a', 64), 'test')",
    "INSERT INTO ingestion.uploads (tenant_id, id, filename, file_format, size, object_key) "
    "VALUES ($1, gen_random_uuid(), 'vendas.csv', 'csv', 10, gen_random_uuid()::text)",
    "INSERT INTO ingestion.dq_reports (tenant_id, batch_id, rows, findings, series_listed) "
    "VALUES ($1, gen_random_uuid(), 1, '[]', 0)",
    "INSERT INTO planning.plan_versions (tenant_id, id, scope, version, name, run_id, created_by) "
    "VALUES ($1, gen_random_uuid(), 'default', 1, 'Plano de dezembro', gen_random_uuid(), 'user-ana')",
    "INSERT INTO forecasting.run_schedules (tenant_id, scope, every, at_time, time_zone) "
    "VALUES ($1, 'default', 'daily', '06:00', 'America/Sao_Paulo')",
    # `support.settings` has a row for each tenant, whatever it saved.
    "INSERT INTO ingestion.dq_settings (tenant_id, referential_integrity) VALUES ($1, 'blocking')",
    "INSERT INTO ingestion.agents (tenant_id, id, name, certificate_sha256) "
    "VALUES ($1, gen_random_uuid(), 'Fábrica 1', repeat('b', 64))",
    "INSERT INTO ingestion.source_mappings (tenant_id, id, agent_id, name, dataset, feeds) "
    "VALUES ($1, gen_random_uuid(), gen_random_uuid(), 'Vendas', 'items', 'items')",
    "INSERT INTO ingestion.source_mapping_versions (tenant_id, mapping_id, version, mapping, sha256) "
    "VALUES ($1, gen_random_uuid(), 1, '{\"columns\": {}, \"filters\": []}', repeat('c', 64))",
    "INSERT INTO webhooks.endpoints (tenant_id, id, url, events, secret, secret_key, created_by) "
    "VALUES ($1, gen_random_uuid(), 'https://hooks.example.com/in', '{plan_version.published}', 's', 'k', 'user-ana')",
    "INSERT INTO webhooks.deliveries (tenant_id, id, endpoint_id, event_id, event_type, event_at, data) "
    "VALUES ($1, gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), 'plan_version.published', now(), '{}')",
)


class Attacker:
    """The console's database credentials, for one tenant, and nothing of the console's code."""

    def __init__(self, connection: asyncpg.Connection, tenant: UUID) -> None:
        self.connection = connection
        self.tenant = tenant

    async def bind(self, record: UUID | str | None = None) -> None:
        await self.connection.execute(f"SELECT set_config('{TENANT_SETTING}', $1, true)", str(self.tenant))
        await self.connection.execute(f"SELECT set_config('{SUPPORT_SETTING}', $1, true)", str(record or ""))

    async def ask(self, who: str = ADA, hours: int = 1) -> UUID:
        access = uuid4()
        async with self.connection.transaction():
            await self.bind()
            await self.connection.execute(
                "INSERT INTO tenancy.support_accesses (tenant_id, id, requested_by, reason, hours) "
                "VALUES ($1, $2, $3, 'The forecast of December failed', $4)",
                self.tenant,
                access,
                who,
                hours,
            )
        return access

    async def insert_record(self, view: str, access: UUID, who: str = ADA, **other: object) -> UUID:
        """The event of a read, on the connection as it is: the caller decides about the transaction."""
        record = uuid4()
        values = {
            "action": "support_access.read",
            "actor_type": "platform_admin",
            "target_type": "support_access",
            "late": timedelta(0),
            **other,
        }
        await self.connection.execute(
            "INSERT INTO audit.events (tenant_id, id, occurred_at, actor_type, actor_id, action, target_type, "
            "target_id, details) VALUES ($1, $2, clock_timestamp() + $3::interval, $4, $5, $6, $7, $8, "
            "jsonb_build_object('view', $9::text))",
            self.tenant,
            record,
            values["late"],
            values["actor_type"],
            who,
            values["action"],
            values["target_type"],
            str(access),
            view,
        )
        return record

    async def record(self, view: str, access: UUID, who: str = ADA, **other: object) -> UUID:
        async with self.connection.transaction():
            await self.bind()
            return await self.insert_record(view, access, who, **other)

    async def look(self, view: str, record: UUID | str | None, isolation: str = "read_committed") -> int:
        async with self.connection.transaction(isolation=isolation):  # type: ignore[arg-type]
            await self.bind(record)
            return int(await self.connection.fetchval(f"SELECT count(*) FROM support.{view}"))  # noqa: S608

    async def try_all(self, access: UUID, views: Sequence[str], who: str = ADA) -> dict[str, int]:
        """What each view answers right after its own record."""
        return {view: await self.look(view, await self.record(view, access, who)) for view in views}


@asynccontextmanager
async def attacker(connect: Connect, database: str, tenant: UUID) -> AsyncIterator[Attacker]:
    connection = await connect(CONSOLE, database)
    try:
        yield Attacker(connection, tenant)
    finally:
        await connection.close()


async def as_api(connect: Connect, database: str, tenant: UUID, sql: str, *args: object) -> str:
    """One statement of the customers' API."""
    connection = await connect(API, database)
    try:
        async with connection.transaction():
            await connection.execute(f"SELECT set_config('{TENANT_SETTING}', $1, true)", str(tenant))
            return str(await connection.execute(sql, *args))
    finally:
        await connection.close()


async def approve(
    connect: Connect, database: str, tenant: UUID, access: UUID, list_version: int = LIST_VERSION
) -> None:
    done = await as_api(
        connect,
        database,
        tenant,
        "UPDATE tenancy.support_accesses SET answer = 'approved', answered_by = $2, list_version = $3 WHERE id = $1",
        access,
        TENANT_ADMIN,
        list_version,
    )
    assert done == "UPDATE 1"


async def shift(connect: Connect, database: str, access: UUID, by: timedelta) -> None:
    """Move an access into the past, as if the time had gone by. Only the administrator can: triggers do not run."""
    connection = await connect(ADMIN, database)
    try:
        await connection.execute("SET session_replication_role = replica")
        done = await connection.execute(
            "UPDATE tenancy.support_accesses SET requested_at = requested_at - $2::interval, "
            "answer_by = answer_by - $2::interval, answered_at = answered_at - $2::interval, "
            "ends_at = ends_at - $2::interval WHERE id = $1",
            access,
            by,
        )
        assert done == "UPDATE 1"
    finally:
        await connection.close()


async def rows_of(connect: Connect, database: str, *tenants: UUID) -> list[str]:
    """A row of each tenant behind every view, and the views' names from the catalog."""
    connection = await connect(ADMIN, database)
    try:
        await connection.execute("SET session_replication_role = replica")  # no foreign keys: the rows only exist
        for tenant in tenants:
            for statement in ROWS:
                await connection.execute(statement, tenant)
        return [row["relname"] for row in await connection.fetch(VIEWS)]
    finally:
        await connection.close()


def run(scenario: Callable[[], Awaitable[None]]) -> None:
    async def main() -> None:
        await scenario()

    asyncio.run(main())
