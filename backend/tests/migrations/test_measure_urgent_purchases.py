"""TEMPORARY, for the draft of #553 only: how long the search for new urgent purchases takes with 1,000,000 proposals.
It fails on purpose, so that `ci` shows the numbers. Removed before the pull request is ready."""

from __future__ import annotations

import asyncio
import uuid
from time import perf_counter

import pytest
from local_database import connect_as
from sqlalchemy import text
from test_ingestion import new_tenant, runtime

from horizon.core.db_roles import ADMIN, WORKER
from horizon.core.tenancy import TenantContext
from horizon.modules.inventory.infrastructure import recommendations_table as table

pytestmark = [pytest.mark.integration, pytest.mark.slow]
COUNT = 1_000_000


def test_measure(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> list[str]:
        acme = await new_tenant(tenants, "acme")
        admin = await connect_as(ADMIN, migrated)
        found = []

        async def add(age: int) -> uuid.UUID:
            made = uuid.uuid4()
            await admin.execute(
                "INSERT INTO inventory.replenishment_calculations (tenant_id, id, plan_version_id, run_id, edits_seq, "
                "status, created_at, created_by, finished_at, order_date, balance_snapshot_id, balance_day, proposed, "
                "skipped) VALUES ($1, $2, $2, $2, 0, 'completed', now() - $3 * interval '1 hour', 'user-1', now(), "
                "current_date, $2, current_date, 1, '{}')",
                *(acme.tenant_id, made, age),
            )
            await admin.execute(
                "INSERT INTO inventory.recommendations (tenant_id, id, calculation_id, state, urgency, item_code, "
                "location_code, order_date, lead_time_days, review_days, expected_receipt, quantity, "
                "suggested_quantity, need, position, reorder_point, order_up_to, below_reorder_point) "
                "SELECT $1, gen_random_uuid(), $2, 'proposed', 0, 'ITEM-' || n / 100, 'L' || n % 100, current_date, 1, "
                "7, current_date, 5, 5, 5, 0, 5, 5, true FROM generate_series(1, $3::int) n",
                *(acme.tenant_id, made, COUNT),
                timeout=900,
            )
            return made

        async def measure(name: str, id_: uuid.UUID) -> None:
            for attempt in range(3):
                async with runtime(WORKER) as (work, _), work.transaction(acme) as connection:
                    await connection.execute(text("SELECT 1"))
                    start = perf_counter()
                    answer = await table.has_new_urgent(connection, id_)
                    found.append(f"{name} #{attempt + 1}: {perf_counter() - start:.2f} s, {answer}")

        try:
            await measure("the first of a tenant", await add(2))
            await measure("all known, not analysed", await add(1))
            await admin.execute("ANALYZE inventory.recommendations", timeout=900)
            newest = await admin.fetchval(
                "SELECT id FROM inventory.replenishment_calculations ORDER BY created_at DESC LIMIT 1"
            )
            await measure("all known, analysed", newest)
        finally:
            await admin.close()
        return found

    pytest.fail("MEASURED " + "; ".join(asyncio.run(scenario())))
