"""Old runs and frozen plans for the tests of their retention: written as the administrator, with the times a test asks
for. Everything is in the throwaway databases of `conftest`."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import asyncpg
from local_database import connect_as
from test_backtest_runs import history
from test_demand_snapshots import committed
from test_ingestion import new_tenant, runtime

from horizon.core.db_roles import ADMIN, API, WORKER
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting.infrastructure import expired_runs_table
from horizon.modules.planning.infrastructure import expired_plans_table

SHA = "0" * 64
YEAR = 366  # days, never less than a year


@dataclass
class Past:
    admin: asyncpg.Connection
    acme: TenantContext
    snapshot_id: uuid.UUID
    work: UnitOfWork  # the worker's
    api: UnitOfWork

    async def run(
        self, days: float, status: str = "completed", *, tenant: TenantContext | None = None, **configuration: Any
    ) -> uuid.UUID:
        """A run that ended so many days ago; one that is `running` began then."""
        run_id = uuid.uuid4()
        await self.admin.execute(
            "INSERT INTO forecasting.runs (tenant_id, id, scope, snapshot_id, as_of, horizon, configuration, "
            "configuration_sha256, code_version, status, output_manifest_sha256, created_at, finished_at) "
            "SELECT $1, $2, 'default', $3, '2025-01-06', 4, $4::jsonb, $5, 'test', $6, "
            "CASE WHEN $6 = 'completed' THEN $5 END, at, CASE WHEN $6 <> 'running' THEN at END "
            "FROM (SELECT now() - $7 * interval '1 day' AS at) t",
            (tenant or self.acme).tenant_id,
            run_id,
            self.snapshot_id,
            json.dumps(configuration),
            SHA,
            status,
            float(days),
        )
        return run_id

    async def publish(self, run_id: uuid.UUID, scope: str = "default") -> None:
        await self.admin.execute(
            "INSERT INTO forecasting.published_runs (tenant_id, scope, run_id) VALUES ($1, $2, $3) "
            "ON CONFLICT (tenant_id, scope) DO UPDATE SET run_id = EXCLUDED.run_id",
            self.acme.tenant_id,
            scope,
            run_id,
        )

    async def plan(
        self, run_id: uuid.UUID, days: float, status: str = "frozen", *, based_on: uuid.UUID | None = None
    ) -> uuid.UUID:
        """A plan version on the run, frozen (or superseded, or made) so many days ago."""
        plan_id, tenant = uuid.uuid4(), self.acme.tenant_id
        await self.admin.execute(
            "INSERT INTO forecasting.run_pins (tenant_id, run_id) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            tenant,
            run_id,
        )
        await self.admin.execute(
            "INSERT INTO planning.plan_versions (tenant_id, id, scope, version, name, run_id, based_on, created_by, "
            "created_at, status, submitted_at, submitted_by, published_at, published_by, superseded_at, frozen_at, "
            "frozen_by) "
            "SELECT $1, $2, 'default', 1 + (SELECT count(*) FROM planning.plan_versions), 'Plan', $3, $4, 'u', at, $5, "
            "CASE WHEN $5 <> 'draft' THEN at END, CASE WHEN $5 <> 'draft' THEN 'u' END, "
            "CASE WHEN $5 IN ('published', 'superseded', 'frozen') THEN at END, "
            "CASE WHEN $5 IN ('published', 'superseded', 'frozen') THEN 'u' END, "
            "CASE WHEN $5 = 'superseded' THEN at END, CASE WHEN $5 = 'frozen' THEN at END, "
            "CASE WHEN $5 = 'frozen' THEN 'u' END FROM (SELECT now() - $6 * interval '1 day' AS at) t",
            tenant,
            plan_id,
            run_id,
            based_on,
            status,
            float(days),
        )
        return plan_id

    async def export(self, run_id: uuid.UUID, expires_in: float, plan_id: uuid.UUID | None = None) -> None:
        """An export that expires in so many days (or did)."""
        await self.admin.execute(
            "INSERT INTO forecasting.exports (tenant_id, id, run_id, kind, format, created_at, expires_at, "
            "plan_version_id, edits_seq) SELECT $1, $2, $3, CASE WHEN $4::uuid IS NULL THEN 'forecast' ELSE 'plan' "
            "END, 'csv', at - interval '7 days', at, $4, CASE WHEN $4::uuid IS NOT NULL THEN 0 END "
            "FROM (SELECT now() + $5 * interval '1 day' AS at) t",
            self.acme.tenant_id,
            uuid.uuid4(),
            run_id,
            plan_id,
            float(expires_in),
        )

    async def subscribe(self, plan: str, years: int | None = None, *, days_ago: float = 60) -> None:
        await self.admin.execute("SET session_replication_role = replica")  # the time is the database's otherwise
        await self.admin.execute(
            "INSERT INTO billing.subscriptions (tenant_id, plan, frozen_plan_years, updated_at) "
            "VALUES ($1, $2, $3, now() - $4 * interval '1 day') ON CONFLICT (tenant_id) DO UPDATE "
            "SET plan = $2, frozen_plan_years = $3, updated_at = EXCLUDED.updated_at",
            self.acme.tenant_id,
            plan,
            years,
            float(days_ago),
        )
        await self.admin.execute("SET session_replication_role = origin")

    async def hold(self) -> None:
        await self.admin.execute(
            "INSERT INTO tenancy.retention_holds (tenant_id, reference) VALUES ($1, 'REQ-1')", self.acme.tenant_id
        )

    async def expire_runs(self, most: int = 500, clock: datetime | None = None) -> tuple[int, int]:
        async with self.work.transaction(self.acme) as connection:
            return await expired_runs_table.expire_runs(connection, most, clock or datetime.now(UTC))

    async def expire_plans(self, most: int = 50, clock: datetime | None = None) -> tuple[int, int, int]:
        async with self.work.transaction(self.acme) as connection:
            return await expired_plans_table.expire_plans(connection, most, clock or datetime.now(UTC))

    async def runs(self) -> set[uuid.UUID]:
        return {row["id"] for row in await self.admin.fetch("SELECT id FROM forecasting.runs")}

    async def plans(self) -> set[uuid.UUID]:
        return {row["id"] for row in await self.admin.fetch("SELECT id FROM planning.plan_versions")}


def with_past(tenants: list[TenantContext], database: str, scenario: Callable[[Past], Awaitable[None]]) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, history())
        admin = await connect_as(ADMIN, database)
        try:
            async with runtime(WORKER) as (work, _), runtime(API) as (api, _):
                await scenario(Past(admin, acme, snapshot.id, work, api))
        finally:
            await admin.close()

    asyncio.run(main())
