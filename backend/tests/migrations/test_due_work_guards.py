"""`core.due_work`, the one tenant table without RLS, hardened (issue #280, ADR-0020): the API's role holds only the
columns its statements need, leases and due times follow the database's clock, and a tenant's rows go with the
tenant. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from test_ingestion import new_tenant, runtime

from horizon.core.db_roles import ADMIN, API
from horizon.core.schedules import LEASE, backoff, due_lag, put_due, run_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork

pytestmark = pytest.mark.integration

KIND = "test-kind"


async def database_now(work: UnitOfWork) -> datetime:
    async with work.engine.connect() as connection:
        now: datetime = (await connection.execute(text("SELECT now()"))).scalar_one()
    return now


async def rows(work: UnitOfWork, tenant: TenantContext) -> list[dict[str, Any]]:
    async with work.engine.connect() as connection:
        found = await connection.execute(
            text("SELECT * FROM core.due_work WHERE tenant_id = :tenant ORDER BY item_id"), {"tenant": tenant.tenant_id}
        )
        return [dict(row) for row in found.mappings()]


def with_api(tenants: list[TenantContext], scenario: Callable[[UnitOfWork, TenantContext], Awaitable[None]]) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        async with runtime(API) as (work, _):
            await scenario(work, acme)

    asyncio.run(main())


def test_the_api_cannot_move_a_row_to_another_tenant_or_item(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, acme: TenantContext) -> None:
        other = await new_tenant(tenants, "other")
        async with work.engine.begin() as connection:
            await put_due(connection, acme.tenant_id, KIND, "one", datetime.now().astimezone())
        for change in ("tenant_id = :other", "kind = 'another-kind'", "item_id = 'two'"):
            with pytest.raises(DBAPIError, match="permission denied"):
                async with work.engine.begin() as connection:
                    await connection.execute(
                        text(f"UPDATE core.due_work SET {change} WHERE tenant_id = :tenant"),  # noqa: S608 - fixed
                        {"tenant": acme.tenant_id, "other": other.tenant_id},
                    )
        with pytest.raises(DBAPIError, match="permission denied"):
            async with work.engine.begin() as connection:
                await connection.execute(text("TRUNCATE core.due_work"))
        assert [row["item_id"] for row in await rows(work, acme)] == ["one"]

    with_api(tenants, scenario)


def test_leases_and_due_times_follow_the_database_s_clock(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, acme: TenantContext) -> None:
        now = await database_now(work)
        async with work.engine.begin() as connection:
            await put_due(connection, acme.tenant_id, KIND, "due", now - timedelta(minutes=1))
            await put_due(connection, acme.tenant_id, KIND, "later", now + timedelta(hours=1))
        assert timedelta(0) < await due_lag(work.engine) < timedelta(minutes=5)
        sent: list[Any] = []
        event.listen(work.engine.sync_engine, "before_cursor_execute", lambda *args: sent.append(args[3]))
        given: list[datetime] = []

        async def starter(context: TenantContext, item: str, due_at: datetime, at: datetime) -> datetime | None:
            given.append(at)
            raise RuntimeError("the start fails, so the row is held back")

        tick = await run_due(work.engine, {KIND: starter})

        assert (tick.started, tick.failed) == (0, 1)  # the row due later is not taken
        found = {row["item_id"]: row for row in await rows(work, acme)}
        taken_at = given[0]
        assert abs(taken_at - now) < timedelta(minutes=1)  # the database's time, given to the starter
        assert found["due"]["leased_until"] - taken_at >= backoff(0) - timedelta(seconds=5)
        assert found["later"]["leased_until"] is None
        # No statement of the tick sent a time of the replica's: each took the database's own.
        assert all(params.get("now") is None for params in sent if isinstance(params, dict) and "now" in params)
        assert await due_lag(work.engine) == timedelta(0)  # held back, the row is not late: `stuck_work` counts it

    with_api(tenants, scenario)


def test_a_lease_lasts_its_length_on_the_database_s_clock(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, acme: TenantContext) -> None:
        now = await database_now(work)
        async with work.engine.begin() as connection:
            await put_due(connection, acme.tenant_id, KIND, "slow", now - timedelta(seconds=1))
        leases: list[timedelta] = []

        async def starter(context: TenantContext, item: str, due_at: datetime, at: datetime) -> datetime | None:
            async with work.engine.connect() as connection:
                lease = await connection.execute(
                    text("SELECT leased_until - :at FROM core.due_work WHERE tenant_id = :tenant"),
                    {"at": at, "tenant": context.tenant_id},
                )
                leases.append(lease.scalar_one())
            return None

        await run_due(work.engine, {KIND: starter})
        assert leases == [LEASE]  # from the moment the row was taken, by the same clock

    with_api(tenants, scenario)


def test_a_tenant_s_due_rows_go_with_the_tenant(migrated: str, tenants: list[TenantContext]) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        other = await new_tenant(tenants, "other")
        async with runtime(API) as (work, _):
            async with work.engine.begin() as connection:
                for tenant, item in ((acme, "one"), (acme, "two"), (other, "one")):
                    await put_due(connection, tenant.tenant_id, KIND, item, datetime.now().astimezone())
            assert len(await rows(work, acme)) == 2
            kept = await rows(work, other)
            async with runtime(ADMIN) as (owner, _), owner.engine.begin() as connection:
                await connection.execute(text("DELETE FROM tenancy.tenants WHERE id = :id"), {"id": acme.tenant_id})
            assert await rows(work, acme) == []
            assert await rows(work, other) == kept  # another tenant's rows stay
        tenants.remove(acme)

    asyncio.run(main())


def test_a_due_row_for_a_tenant_that_does_not_exist_is_refused(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, acme: TenantContext) -> None:
        with pytest.raises(IntegrityError, match="due_work_tenant_fkey"):
            async with work.engine.begin() as connection:
                await put_due(connection, uuid.uuid4(), KIND, "one", datetime.now().astimezone())

    with_api(tenants, scenario)
