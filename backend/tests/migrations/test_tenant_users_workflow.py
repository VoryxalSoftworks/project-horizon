"""The ClickHouse users of a new tenant through the scheduler and the worker of the billing queue (issue #608), on a
throwaway database of each.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

import asyncpg
import pytest
from console_support import work_as
from temporalio.client import Client
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment
from temporalio.worker import Worker
from test_ingestion import grants, new_tenant

from horizon.core.clickhouse import (
    ClickHouse,
    ClickHouseError,
    TenantIdentities,
    admin_credentials,
    ensure_service_users,
    provision_tenant_users_maker,
    tenant_users_name,
)
from horizon.core.db_roles import ADMIN, API, PROVISIONER, WORKER
from horizon.core.schedules import run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect as connect_temporal
from horizon.core.tenancy import TenantContext, use_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped, workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints.scheduler import WHILE_CLOSED, starters
from horizon.entrypoints.worker import REGISTRY
from horizon.modules.billing import api as billing
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application.clickhouse_users import make_users
from horizon.modules.tenancy.domain.errors import TenantNotActive

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]


@dataclass
class World:
    api: UnitOfWork
    worker: UnitOfWork
    provisioner: UnitOfWork
    temporal: Client
    clickhouse: ClickHouse
    identities: TenantIdentities
    acme: TenantContext

    async def tick(self) -> None:
        """One look of the scheduler, at this kind alone."""
        only = {tenancy.USERS_KIND: starters(self.api, self.temporal, grants())[tenancy.USERS_KIND]}
        assert (await run_due(self.api.engine, only, while_closed=WHILE_CLOSED)).failed == 0

    async def signs_in(self) -> bool:
        try:
            for who in (
                await self.identities.reader(self.acme.tenant_id),
                await self.identities.batch(self.acme.tenant_id),
            ):
                await self.clickhouse.query(who, "SELECT 1 AS n")
        except ClickHouseError:
            return False
        return True


def with_world(tenants: list[TenantContext], scenario: Callable[[World], Awaitable[None]]) -> None:
    async def main() -> None:
        settings = load_settings(local_database_role=ADMIN)
        clickhouse, identities = ClickHouse.from_settings(settings), TenantIdentities.from_settings(settings)
        admin = admin_credentials(settings)
        assert clickhouse is not None and identities is not None and admin is not None
        try:
            await ensure_service_users(clickhouse, admin, identities)
            acme = await new_tenant(tenants, "acme")
            async with work_as(API) as api, work_as(WORKER) as worker, work_as(PROVISIONER) as own:
                client = await connect_temporal(load_settings())
                await scenario(World(api, worker, own, client, clickhouse, identities, acme))
        finally:
            await clickhouse.aclose()

    asyncio.run(main())


def serving(world: World) -> Worker:
    return Worker(
        world.temporal,
        task_queue=billing.BILLING_TASK_QUEUE,
        workflows=REGISTRY[billing.BILLING_TASK_QUEUE].workflows,
        activities=tenancy.clickhouse_users_activities(world.worker, world.clickhouse, world.identities),
        interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(world.worker))],
    )


def test_the_worker_makes_both_users_and_says_so(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(world: World) -> None:
        asking = asyncio.create_task(tenancy.have_users_made(world.provisioner, world.acme))
        async with serving(world), asyncio.timeout(60):
            while not asking.done():
                await world.tick()
                await asyncio.sleep(0.2)
        await asking
        assert await world.signs_in()

        await tenancy.have_users_made(world.provisioner, world.acme, wait=timedelta(0))  # nothing more to ask for
        async with world.api.engine.connect() as connection:
            left = await connection.exec_driver_sql(
                "SELECT count(*) FROM core.due_work WHERE kind = 'clickhouse-users'"
            )
            assert left.scalar_one() == 0

    with_world(tenants, scenario)


def test_it_may_be_asked_for_again_after_it_failed(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    """The id is one for each tenant, so a run that ended must not keep the next one from starting."""

    async def scenario(world: World) -> None:
        id_ = workflow_id(str(world.acme.tenant_id), tenancy.USERS_KIND, "users")
        for _ in range(2):
            with pytest.raises(tenancy.ClickHouseUsersNotMade):
                await tenancy.have_users_made(world.provisioner, world.acme, wait=timedelta(0))
            await world.tick()
            assert (await world.temporal.get_workflow_handle(id_).describe()).status is not None
            await world.temporal.get_workflow_handle(id_).terminate()
            await asyncio.sleep(
                1.1
            )  # grants for one id made in the same second are the same grant; looks are 30 s apart
        with pytest.raises(tenancy.ClickHouseUsersNotMade):
            await tenancy.have_users_made(world.provisioner, world.acme, wait=timedelta(0))
        await world.tick()
        with pytest.raises(tenancy.ClickHouseUsersNotMade):
            await tenancy.have_users_made(world.provisioner, world.acme, wait=timedelta(0))
        await world.tick()  # asked for again while it runs: the same one goes on
        async with serving(world):
            await asyncio.wait_for(world.temporal.get_workflow_handle(id_).result(), 60)
        assert await world.signs_in()

    with_world(tenants, scenario)


def test_a_repeat_changes_nothing(migrated: str, clickhouse_database: str, tenants: list[TenantContext]) -> None:
    async def scenario(world: World) -> None:
        await make_users(world.worker, world.clickhouse, world.identities, world.acme)
        # Of a later password: a user that exists keeps its own, so a tenant that works goes on working.
        later = TenantIdentities(world.identities._keys, world.identities._key_ref, 3)  # noqa: SLF001
        admin = admin_credentials(load_settings(local_database_role=ADMIN))
        assert admin is not None
        await provision_tenant_users_maker(world.clickhouse, admin, later)
        await make_users(world.worker, world.clickhouse, later, world.acme)
        assert await world.signs_in()

    with_world(tenants, scenario)


def test_a_closed_tenant_gets_none(
    migrated: str,
    clickhouse_database: str,
    tenants: list[TenantContext],
    connect: Callable[[str, str], Awaitable[asyncpg.Connection]],
) -> None:
    assert tenancy.USERS_KIND not in WHILE_CLOSED  # the scheduler starts nothing for it

    async def scenario(world: World) -> None:
        unknown = TenantContext(UUID(int=1))
        with pytest.raises(TenantNotActive):
            await make_users(world.worker, world.clickhouse, world.identities, unknown)
        administrator = await connect(ADMIN, migrated)
        await administrator.execute("UPDATE tenancy.tenants SET status = 'closing'")
        await administrator.close()
        with pytest.raises(TenantNotActive):
            await make_users(world.worker, world.clickhouse, world.identities, world.acme)
        assert not await world.signs_in()

    with_world(tenants, scenario)


def test_what_fails_says_why_without_a_value(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(world: World) -> None:
        admin = admin_credentials(load_settings(local_database_role=ADMIN))
        assert admin is not None
        await world.clickhouse.execute(admin, f"DROP USER {tenant_users_name(clickhouse_database)}")
        [make] = tenancy.clickhouse_users_activities(world.worker, world.clickhouse, world.identities)
        [unset] = tenancy.clickhouse_users_activities(world.worker, None, None)
        with use_tenant(world.acme):
            grant = await grants().issue(
                world.acme, workflow_id(str(world.acme.tenant_id), tenancy.USERS_KIND, "users")
            )
            for run, retried in ((make, True), (unset, False)):
                with pytest.raises(ApplicationError) as failed:
                    await ActivityEnvironment().run(run, TenantScoped(grant=grant))
                assert failed.value.non_retryable is not retried
                assert world.acme.tenant_id.hex not in str(failed.value)

    with_world(tenants, scenario)
