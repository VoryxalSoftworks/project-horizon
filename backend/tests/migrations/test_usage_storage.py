"""What the daily usage job counts beside active series (issue #319): planner seats, and the bytes in the lake and in
ClickHouse, on the local stack, with the identities that the worker has. Run `make up` first."""

from __future__ import annotations

import asyncio
import io
import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, timedelta
from typing import Any

import asyncpg
import pytest
from temporalio import activity, workflow
from temporalio.client import WorkflowFailureError
from temporalio.exceptions import ActivityError
from temporalio.worker import Replayer, Worker
from test_clickhouse_projections import Serving, run_with_serving, serving
from test_cross_tenant_storage import serving_tables, writes
from test_ingestion import grants, new_tenant, runtime

from horizon.core import clickhouse, clickhouse_erasure
from horizon.core.clickhouse import ClickHouseError, provision_tenant
from horizon.core.clickhouse_size import tenant_bytes
from horizon.core.db_roles import ADMIN, API, WORKER
from horizon.core.lake_size import Listed, stored_bytes
from horizon.core.platform.object_storage import ListedObject, ListingPage, ObjectStorage, ObjectStorageError
from horizon.core.settings import load_settings
from horizon.core.temporal import connect as connect_temporal
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import RETRY_POLICY, workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.modules.billing import api as billing
from horizon.modules.billing.domain.usage import SEAT_ROLES
from horizon.modules.billing.workflows.daily_usage import EXPIRE, RECORD, USAGE_KIND, UsageInput
from horizon.modules.tenancy import api as tenancy

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
DAY = date(2026, 12, 16)


async def join(connection: asyncpg.Connection, tenant: TenantContext, *roles: str, state: str = "active") -> None:
    member = uuid.uuid4()
    await connection.execute(
        "INSERT INTO tenancy.members (tenant_id, id, user_id, roles, state, expires_at) "
        "VALUES ($1, $2, $3, $4, $5, CASE WHEN $5 = 'invited' THEN now() + interval '1 day' END)",
        tenant.tenant_id,
        member,
        str(member),
        list(roles),
        state,
    )


async def put(storage: ObjectStorage, tenant: TenantContext, name: str, size: int) -> None:
    key = f"tenant={tenant.tenant_id}/{name}"
    await storage.put(key, io.BytesIO(b"x" * size), tags={}, content_type="text/plain")


# ---- planner seats ---------------------------------------------------------------------------------------- #


def test_a_seat_is_an_active_member_who_can_edit_a_plan(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        admin = await connect(ADMIN, migrated)
        try:
            await join(admin, acme, "demand-planner")
            await join(admin, acme, "supply-planner", "demand-planner", "tenant-admin")  # one user, one seat
            for role in ("tenant-admin", "planning-admin", "contributor", "approver", "viewer"):
                await join(admin, acme, role)
            await join(admin, acme)
            await join(admin, acme, "demand-planner", state="invited")
            await join(admin, acme, "demand-planner", state="disabled")
            await join(admin, globex, "supply-planner")
        finally:
            await admin.close()
        async with runtime(WORKER) as (work, _):  # as the role that counts, with its own grants
            assert await tenancy.count_active_members(work, acme, SEAT_ROLES) == 2
            assert await tenancy.count_active_members(work, globex, SEAT_ROLES) == 1

    asyncio.run(scenario())


# ---- the lake --------------------------------------------------------------------------------------------- #


def test_the_lake_is_summed_over_pages_and_old_versions_are_not_counted(
    tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        acme, globex = TenantContext(uuid.uuid4()), TenantContext(uuid.uuid4())
        tenants.extend((acme, globex))
        async with runtime(ADMIN) as (_, admin), runtime(WORKER) as (_, storage):
            listing, pages = storage._client.list_objects_v2, []

            def small(**asked: Any) -> Any:  # noqa: ANN401
                pages.append(asked)
                return listing(**{**asked, "MaxKeys": 3})

            monkeypatch.setattr(storage._client, "list_objects_v2", small)
            for number in range(8):
                await put(admin, acme, f"raw/{number}", 10)
            await put(admin, acme, "raw/0", 1)  # over the first one, whose version stays
            await put(admin, acme, "outputs/forecast_runs/run=1/x", 100)
            await put(admin, globex, "raw/0", 7)

            assert await stored_bytes(storage, acme, start=Listed(), reached=lambda _: None) == 171
            assert len(pages) >= 3  # a store may end with an empty page
            assert await stored_bytes(storage, globex, start=Listed(), reached=lambda _: None) == 7
            nobody = TenantContext(uuid.uuid4())
            assert await stored_bytes(storage, nobody, start=Listed(), reached=lambda _: None) == 0

    asyncio.run(scenario())


# ---- ClickHouse ------------------------------------------------------------------------------------------- #


def test_every_table_is_shared_by_the_rows_of_each_tenant(clickhouse_database: str) -> None:
    async def scenario(s: Serving) -> None:
        reads = clickhouse.Serving(s.clickhouse, s.identities)
        acme, globex, nobody = await s.tenant(), await s.tenant(), await s.tenant()
        every = await clickhouse_erasure.tenant_tables(s.clickhouse, s.admin)
        tables = [table for table in every if table not in clickhouse_erasure.NOT_THE_TENANTS_OWN]
        assert {*tables} == {t for t in await serving_tables(s, clickhouse_database) if not t.endswith("_all")}
        for table in tables:
            await s.clickhouse.execute(s.admin, f"SYSTEM STOP MERGES {clickhouse_database}.{table}")
            for tenant in (acme, globex, globex, globex):
                assert await writes(s, table, await s.identities.batch(tenant), tenant)

        ours, theirs = [await tenant_bytes(reads, TenantContext(tenant)) for tenant in (acme, globex)]

        assert set(ours) == set(theirs) == set(tables)  # all of them, with no grant of its own
        sizes = await s.clickhouse.query(
            s.admin,
            "SELECT name, total_rows, total_bytes FROM system.tables "
            "WHERE database = {db:String} AND engine LIKE '%MergeTree'",
            {"db": clickhouse_database},
        )
        shares = set()
        for row in sizes:
            table, rows, size = str(row["name"]), int(str(row["total_rows"])), int(str(row["total_bytes"]))
            if table in tables:
                assert size - 1 <= ours[table] + theirs[table] <= size  # nothing is lost but a fraction
                assert ours[table] == size // rows  # it has one row
                shares.add(rows)
        assert shares == {2, 4}  # tables that drop a repeated insert have one row of each tenant
        assert await tenant_bytes(reads, TenantContext(nobody)) == {}
        with pytest.raises(ClickHouseError):  # it sees the size of a table, not who holds which part
            await reads.query(TenantContext(acme), "SELECT count() AS n FROM system.parts")

    run_with_serving(scenario)


# ---- the daily job ---------------------------------------------------------------------------------------- #


class SomeoneElses:
    """A lake whose listing has a key of another tenant: refused, and asking again does not help."""

    async def page(self, prefix: str, more: str | None) -> ListingPage:
        return ListingPage([ListedObject(f"tenant={uuid.uuid4()}/raw/a", 10)], None)


class BreaksOnce:
    """The lake, listed two keys at a time, which does not answer once, after the first page."""

    def __init__(self, storage: ObjectStorage) -> None:
        self.storage = storage
        self.asked: list[bool] = []  # of each page, whether it goes on from another

    async def page(self, prefix: str, more: str | None) -> ListingPage:
        self.asked.append(more is not None)
        if len(self.asked) == 2:
            raise ObjectStorageError("no answer")
        listing = self.storage._client.list_objects_v2
        self.storage._client.list_objects_v2 = lambda **asked: listing(**{**asked, "MaxKeys": 2})  # type: ignore[assignment,method-assign]
        try:
            return await self.storage.page(prefix, more)
        finally:
            self.storage._client.list_objects_v2 = listing  # type: ignore[method-assign]


async def daily(work: UnitOfWork, api: UnitOfWork, acme: TenantContext, activities: Sequence[Any]) -> int:
    """The day's workflow, from its start to its result."""
    client, issuer = await connect_temporal(load_settings()), grants()
    async with Worker(
        client,
        task_queue=billing.BILLING_TASK_QUEUE,
        workflows=billing.WORKFLOWS,
        activities=activities,
        interceptors=[TenantGrantInterceptor(issuer, GrantRuns.in_postgres(work))],
    ):
        await billing.start_daily_usage(client, issuer, StartedRuns.in_postgres(api), acme, DAY)
        handle = client.get_workflow_handle_for(
            billing.WORKFLOWS[0].run, workflow_id(str(acme.tenant_id), billing.DAILY_KIND, DAY.isoformat())
        )
        result: int = await asyncio.wait_for(handle.result(), 60)
        return result


async def of_the_day(api: UnitOfWork, tenant: TenantContext) -> dict[str, int]:
    report = await billing.usage_report(api, tenant, DAY)
    return {meter.meter.value: quantity for meter in report.meters for day, quantity in meter.days if day == DAY}


async def forty_two(_: TenantContext, __: date) -> int:
    return 42


def test_the_day_records_every_meter_and_a_stopped_listing_goes_on(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        admin = await connect(ADMIN, migrated)
        try:
            await join(admin, acme, "demand-planner")
        finally:
            await admin.close()
        async with (
            serving() as s,
            runtime(API) as (api, _),
            runtime(WORKER) as (work, storage),
            runtime(ADMIN) as (_, root),
        ):
            await provision_tenant(s.clickhouse, s.admin, s.identities, acme.tenant_id)
            assert await writes(s, "forecast", await s.identities.batch(acme.tenant_id), acme.tenant_id)
            for number in range(5):
                await put(root, acme, f"raw/{number}", 1000)
            reads = clickhouse.Serving(s.clickhouse, s.identities)
            held = sum((await tenant_bytes(reads, acme)).values())
            lake = BreaksOnce(storage)
            counts = billing.worker_activities(work, forty_two, lake=lake, serving=reads)  # type: ignore[arg-type]

            assert await daily(work, api, acme, counts) == 42

            assert held > 0
            assert await of_the_day(api, acme) == {
                "active_series": 42,
                "planner_seats": 1,
                "storage_bytes": 5000 + held,
            }
            assert lake.asked == [False, True, True, True]  # the second attempt did not begin again

    asyncio.run(scenario())


def test_one_failed_count_leaves_the_others_and_half_a_storage_count_is_not_recorded(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        async with (
            serving() as s,
            runtime(API) as (api, _),
            runtime(WORKER) as (work, storage),
            runtime(ADMIN) as (_, root),
        ):
            await put(root, acme, "raw/0", 1000)
            reads = clickhouse.Serving(s.clickhouse, s.identities)  # the tenant has no user there: it is refused
            with pytest.raises(WorkflowFailureError):
                await daily(work, api, acme, billing.worker_activities(work, forty_two, lake=storage, serving=reads))
            assert await of_the_day(api, acme) == {"active_series": 42, "planner_seats": 0}

            await provision_tenant(s.clickhouse, s.admin, s.identities, globex.tenant_id)
            assert await writes(s, "forecast", await s.identities.batch(globex.tenant_id), globex.tenant_id)
            assert await tenant_bytes(reads, globex)  # ClickHouse is counted, and the lake is not
            counts = billing.worker_activities(work, forty_two, lake=SomeoneElses(), serving=reads)  # type: ignore[arg-type]
            with pytest.raises(WorkflowFailureError):
                await daily(work, api, globex, counts)
            assert await of_the_day(api, globex) == {"active_series": 42, "planner_seats": 0}

    asyncio.run(scenario())


@workflow.defn(name=USAGE_KIND, sandboxed=False)  # the sandbox would import this file, and its native modules, again
class BeforeSeats:
    """The workflow as it was before #319, whose runs may still be open when a worker with the new one starts."""

    @workflow.run
    async def run(self, arg: UsageInput) -> int:
        recorded, failed = 0, None
        try:
            recorded = await workflow.execute_activity(
                RECORD,
                arg,
                result_type=int,
                start_to_close_timeout=timedelta(minutes=10),
                schedule_to_close_timeout=timedelta(hours=2),
                retry_policy=RETRY_POLICY,
            )
        except ActivityError as error:
            failed = error
        if workflow.patched("usage-retention"):
            await workflow.execute_activity(
                EXPIRE,
                arg,
                result_type=int,
                start_to_close_timeout=timedelta(minutes=1),
                schedule_to_close_timeout=timedelta(minutes=30),
                retry_policy=RETRY_POLICY,
            )
        if failed is not None:
            raise failed
        return recorded


@activity.defn(name=RECORD)
async def recorded(_: UsageInput) -> int:
    return 1


@activity.defn(name=EXPIRE)
async def expired(_: UsageInput) -> int:
    return 0


def test_a_day_that_began_before_the_new_meters_goes_on() -> None:
    async def scenario() -> None:
        client, queue = await connect_temporal(load_settings()), f"test-{uuid.uuid4()}"
        acme = TenantContext(uuid.uuid4())
        name = workflow_id(str(acme.tenant_id), USAGE_KIND, DAY.isoformat())
        arg = UsageInput(grant=await grants().issue(acme, name), day=DAY.isoformat())
        async with Worker(client, task_queue=queue, workflows=[BeforeSeats], activities=[recorded, expired]):
            handle = await client.start_workflow(BeforeSeats.run, arg, id=name, task_queue=queue)
            assert await asyncio.wait_for(handle.result(), 60) == 1
        replayer = Replayer(workflows=billing.WORKFLOWS, data_converter=client.data_converter)
        await replayer.replay_workflow(await handle.fetch_history())

    asyncio.run(scenario())
