"""Delivery of outbox events (issue #271, 02-data-platform §5), on a migrated throwaway database and the local
stack: events written by the worker's role, made due by the trigger, started by the scheduler, delivered by a
worker in each tenant's context, parked when they keep failing and purged after their retention.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from local_database import Connect
from opentelemetry import metrics as otel_metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.worker import UnsandboxedWorkflowRunner, Worker
from test_ingestion import grants, new_tenant, runtime

from horizon.core.db_roles import API, OWNER, WORKER
from horizon.core.outbox import Consumer, Event, first_delivery, write_event
from horizon.core.schedules import run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows import outbox_dispatch as dispatch
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns

pytestmark = pytest.mark.integration

TOPIC = "forecasting.run_completed"
DUE_ROW = "SELECT due_at, leased_until FROM core.due_work WHERE tenant_id = :t AND kind = 'outbox-dispatch'"


def stack(
    tenants: list[TenantContext], scenario: Callable[[UnitOfWork, UnitOfWork, list[TenantContext]], Awaitable[None]]
) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        globex = await new_tenant(tenants, "globex")
        async with runtime(API) as (api_work, _), runtime(WORKER) as (worker_work, _):
            await scenario(api_work, worker_work, [acme, globex])

    asyncio.run(main())


async def emit(work: UnitOfWork, context: TenantContext, n: int = 1) -> list[uuid.UUID]:
    """`n` events of `context`, each in its own transaction, as the worker writes them."""
    made = []
    for i in range(n):
        event_id = uuid.uuid4()
        async with work.transaction(context) as connection:
            await write_event(connection, context, event_id, TOPIC, {"run_id": f"r{i}"})
        made.append(event_id)
    return made


async def state(work: UnitOfWork, context: TenantContext) -> dict[uuid.UUID, tuple[bool, str | None]]:
    """Each event: whether it is delivered, and the failure it was parked with."""
    async with work.transaction(context) as connection:
        found = await connection.execute(text("SELECT event_id, dispatched_at IS NOT NULL, failure FROM core.outbox"))
        return {row[0]: (row[1], row[2]) for row in found}


async def due_row(api: UnitOfWork, context: TenantContext) -> tuple[datetime, datetime | None] | None:
    async with api.engine.connect() as connection:
        row = (await connection.execute(text(DUE_ROW), {"t": context.tenant_id})).first()
    return None if row is None else (row[0], row[1])


async def aged(work: UnitOfWork, context: TenantContext, n: int, *, created_days: int, dispatched_days: int) -> None:
    """`n` delivered events of `context`, made and delivered that many days ago."""
    async with work.transaction(context) as connection:
        await connection.execute(
            text(
                "INSERT INTO core.outbox (tenant_id, event_id, topic, payload, created_at, dispatched_at) "
                "SELECT CAST(:t AS uuid), gen_random_uuid(), :topic, CAST('{}' AS jsonb), "
                "now() - make_interval(days => :created), now() - make_interval(days => :dispatched) "
                "FROM generate_series(1, :n)"
            ),
            {"t": context.tenant_id, "topic": TOPIC, "created": created_days, "dispatched": dispatched_days, "n": n},
        )


async def result(client: Client, wid: str) -> dispatch.Dispatched:
    done: dispatch.Dispatched = await client.get_workflow_handle(wid, result_type=dispatch.Dispatched).result()
    return done


class Effects:
    """A consumer whose effect is a row it would write: here a list, recorded only on a first delivery."""

    def __init__(self, work: UnitOfWork, *, fail: int = 0, refuse: bool = False) -> None:
        self.work, self.fail, self.refuse = work, fail, refuse
        self.made: list[uuid.UUID] = []
        self.calls = 0
        self.consumer = Consumer("tests.count_runs", TOPIC, self.handle)

    async def handle(self, context: TenantContext, event: Event) -> None:
        self.calls += 1
        if self.refuse:
            raise ApplicationError("refused", type="ConsumerRefused", non_retryable=True)
        if self.calls <= self.fail:
            raise RuntimeError("a dependency is down")
        async with self.work.transaction(context) as connection:
            if await first_delivery(connection, context, self.consumer, event):
                self.made.append(event.event_id)


def test_an_event_makes_its_tenant_due_though_the_worker_has_no_grant_on_due_work(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        with pytest.raises(DBAPIError, match="permission denied"):
            async with worker.engine.connect() as connection:
                await connection.execute(text("SELECT 1 FROM core.due_work"))
        assert await due_row(api, acme) is None
        [first] = await emit(worker, acme)
        row = await due_row(api, acme)
        assert row is not None and row[1] is None
        assert await due_row(api, globex) is None  # only the inserted event's tenant
        async with api.engine.begin() as connection:  # the scheduler holds the row
            await connection.execute(
                text("UPDATE core.due_work SET due_at = '2026-01-01', leased_until = now() + interval '10 minutes'")
            )
        async with worker.transaction(acme) as connection:  # the same event again inserts nothing
            assert not await write_event(connection, acme, first, TOPIC, {"run_id": "r0"})
        held = await due_row(api, acme)
        assert held is not None and held[0] == datetime(2026, 1, 1, tzinfo=UTC) and held[1] is not None
        await emit(worker, acme)
        moved = await due_row(api, acme)
        assert moved is not None and moved[0] > datetime(2026, 1, 1, tzinfo=UTC) and moved[1] is None

    stack(tenants, scenario)
    assert asyncio.run(_function_grants(connect, migrated)) == (
        False,
        False,
        False,
        True,  # SECURITY DEFINER
        ["search_path=pg_catalog, pg_temp"],  # no schema a caller could put an object in
    )


async def _function_grants(connect: Connect, migrated: str) -> tuple[bool, bool, bool, bool, list[str]]:
    owner = await connect(OWNER, migrated)
    try:
        row = await owner.fetchrow(
            "SELECT has_function_privilege('public', 'core.outbox_due()', 'EXECUTE'), "
            "has_function_privilege('api_rt', 'core.outbox_due()', 'EXECUTE'), "
            "has_function_privilege('worker_rt', 'core.outbox_due()', 'EXECUTE'), "
            "prosecdef, proconfig FROM pg_proc WHERE oid = 'core.outbox_due()'::regprocedure"
        )
    finally:
        await owner.close()
    assert row is not None
    return (row[0], row[1], row[2], row[3], list(row[4]))


def test_pending_events_are_read_per_tenant_oldest_first_in_bounded_batches(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        made = await emit(worker, acme, 3)
        other = await emit(worker, globex, 1)
        assert await dispatch.pending_events(worker, acme, batch=2) == made[:2]
        assert await dispatch.pending_events(worker, globex) == other
        effects = Effects(worker)
        assert await dispatch.deliver_event(worker, acme, made[0], [effects.consumer])
        assert await dispatch.pending_events(worker, acme, batch=2) == made[1:]

    stack(tenants, scenario)


def test_a_repeated_delivery_has_one_effect_and_a_topic_without_consumers_is_delivered(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        [event_id] = await emit(worker, acme)
        effects = Effects(worker)
        elsewhere = Consumer("tests.other_topic", "planning.plan_published", effects.handle)
        assert await dispatch.deliver_event(worker, acme, event_id, [effects.consumer, elsewhere])
        assert not await dispatch.deliver_event(worker, acme, event_id, [effects.consumer])  # delivered already
        async with worker.transaction(acme) as connection:  # a crash before the event was marked delivered
            await connection.execute(text("UPDATE core.outbox SET dispatched_at = NULL"))
        assert await dispatch.deliver_event(worker, acme, event_id, [effects.consumer])
        assert (effects.calls, effects.made) == (2, [event_id])  # delivered twice, one effect
        [lonely] = await emit(worker, acme)
        assert await dispatch.deliver_event(worker, acme, lonely, [])
        assert (await state(worker, acme))[lonely] == (True, None)

    stack(tenants, scenario)


def test_a_consumer_s_records_are_its_tenant_s_only(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        [event_id] = await emit(worker, acme)
        effects = Effects(worker)
        assert await dispatch.deliver_event(worker, acme, event_id, [effects.consumer])
        async with worker.transaction(globex) as connection:
            assert (await connection.execute(text("SELECT count(*) FROM core.consumed_events"))).scalar() == 0
        with pytest.raises(DBAPIError, match="row-level security"):
            async with worker.transaction(globex) as connection:
                await connection.execute(
                    text("INSERT INTO core.consumed_events (tenant_id, consumer, event_id) VALUES (:t, 'a.b', :e)"),
                    {"t": acme.tenant_id, "e": uuid.uuid4()},
                )

    stack(tenants, scenario)


def test_the_api_reads_events_and_neither_runtime_writes_due_work_or_api_marks_events(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        await emit(worker, acme)
        async with api.transaction(acme) as connection:
            assert (await connection.execute(text("SELECT count(*) FROM core.outbox"))).scalar() == 1
        for statement in ("UPDATE core.outbox SET dispatched_at = now()", "DELETE FROM core.outbox"):
            with pytest.raises(DBAPIError, match="permission denied"):
                async with api.transaction(acme) as connection:
                    await connection.execute(text(statement))

    stack(tenants, scenario)


def test_delivered_events_go_after_their_retention_in_bounded_deletes(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        await aged(worker, acme, 2_500, created_days=9, dispatched_days=8)
        await aged(worker, acme, 3, created_days=2, dispatched_days=1)
        await emit(worker, acme)  # pending
        await aged(worker, globex, 1, created_days=9, dispatched_days=8)
        assert await dispatch.purge_delivered(worker, acme, batch=1_000, max_statements=2) == 2_000  # bounded
        assert await dispatch.purge_delivered(worker, acme, batch=1_000) == 500
        left = await state(worker, acme)
        assert len(left) == 4 and sum(1 for delivered, _ in left.values() if not delivered) == 1
        assert len(await state(worker, globex)) == 1  # another tenant's events wait for its own purge

    stack(tenants, scenario)


def test_the_starter_starts_a_dispatcher_only_when_there_is_work(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        issuer = grants()
        issued: list[tuple[str, timedelta]] = []
        real = type(issuer).issue

        async def spy(self: Any, context: TenantContext, wid: str, ttl: timedelta = timedelta(hours=24)) -> Any:  # noqa: ANN401
            issued.append((wid, ttl))
            return await real(self, context, wid, ttl)

        monkeypatch.setattr(type(issuer), "issue", spy)
        client = await connect(load_settings())
        start = dispatch.dispatch_starter(api, client, issuer)
        now = datetime.now(UTC)
        expected = workflow_id(str(acme.tenant_id), dispatch.KIND, dispatch.ITEM)
        handle = client.get_workflow_handle(expected)
        try:
            await emit(worker, acme)
            assert await start(acme, dispatch.ITEM, now, now) == now + dispatch.LOOK
            assert issued == [(expected, dispatch.BUDGET)]
            described = await handle.describe()
            timeout = described.raw_description.execution_config.workflow_execution_timeout
            assert timeout.ToTimedelta() == dispatch.BUDGET  # it stops before its grant expires
            assert await start(acme, dispatch.ITEM, now, now) == now + dispatch.LOOK  # running: refused, look again
        finally:
            await handle.terminate("test")
        assert await start(globex, dispatch.ITEM, now, now) is None  # nothing to deliver or purge
        await aged(worker, globex, 1, created_days=2, dispatched_days=1)
        purge_at = await start(globex, dispatch.ITEM, now, now)
        assert purge_at is not None and purge_at > now + timedelta(days=5)  # only a purge, later
        assert len(issued) == 1  # no grant while acme's ran; nothing started for globex
        assert len(await state(worker, globex)) == 1

    stack(tenants, scenario)


def test_an_event_written_while_the_scheduler_holds_the_row_is_not_left(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        await emit(worker, acme)
        await emit(worker, globex)

        async def racing(context: TenantContext, item: str, due_at: datetime, now: datetime) -> datetime | None:
            if context.tenant_id == acme.tenant_id:  # an event commits while this start runs
                await emit(worker, acme)
            return None  # the starter found nothing left

        tick = await run_due(api.engine, {dispatch.KIND: racing})  # on the database's clock, like the rows' due times
        assert tick.started == 2
        assert await due_row(api, acme) is not None  # its due time moved: kept for the next tick
        assert await due_row(api, globex) is None

    stack(tenants, scenario)


class Measured:
    """The dispatcher's instruments, read from memory, by name."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.reader = InMemoryMetricReader()
        provider = MeterProvider(metric_readers=[self.reader])
        monkeypatch.setattr(dispatch, "_instruments", {})
        monkeypatch.setattr(otel_metrics, "get_meter", lambda name, *_, **__: provider.get_meter(name))

    def values(self, name: str) -> list[float]:
        data = self.reader.get_metrics_data()
        found = [
            m
            for rm in (data.resource_metrics if data else [])
            for sm in rm.scope_metrics
            for m in sm.metrics
            if m.name == name
        ]
        return [getattr(point, "value", getattr(point, "sum", 0)) for m in found for point in m.data.data_points]


async def next_look() -> None:
    """Wait until a new second. A grant is named by its workflow id and the second it was issued, and drives one run
    (`horizon.core.workflows.runs`). The scheduler looks every 30 s: only a test starts this fixed id twice in one."""
    await asyncio.sleep(1.05)


def dispatcher(client: Client, queue: str, worker: UnitOfWork, consumers: list[Consumer], **options: Any) -> Worker:  # noqa: ANN401
    return Worker(
        client,
        task_queue=queue,
        workflows=[dispatch.OutboxDispatchWorkflow],
        activities=list(dispatch.dispatch_activities(worker, consumers)),
        interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(worker))],
        **options,
    )


def test_a_dispatcher_delivers_in_order_retries_parks_a_refused_event_and_spares_other_tenants(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = f"test-outbox-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(dispatch, "TASK_QUEUE", queue)
    measured = Measured(monkeypatch)

    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        flaky = Effects(worker, fail=2)  # acme's consumer fails twice, then waits for the gate, then works
        refusing = Effects(worker, refuse=True)  # globex's refuses
        gate = asyncio.Event()

        async def by_tenant(context: TenantContext, event: Event) -> None:
            if context.tenant_id == acme.tenant_id:
                if flaky.calls >= 2:  # noqa: PLR2004 - after its two failures
                    await gate.wait()
                await flaky.handle(context, event)
            else:
                await refusing.handle(context, event)

        consumer = Consumer("tests.count_runs", TOPIC, by_tenant)
        order: list[uuid.UUID] = []
        original = dispatch.deliver_event

        async def recorded(work: UnitOfWork, context: TenantContext, event_id: uuid.UUID, c: Any) -> bool:  # noqa: ANN401
            if context.tenant_id == acme.tenant_id:
                order.append(event_id)
            return await original(work, context, event_id, c)

        monkeypatch.setattr(dispatch, "deliver_event", recorded)
        acme_events = await emit(worker, acme, 3)
        globex_events = await emit(worker, globex, 1)
        client = await connect(load_settings())
        now = datetime.now(UTC)
        async with dispatcher(client, queue, worker, [consumer]):
            start = dispatch.dispatch_starter(api, client, grants())
            for context in both:
                await start(context, dispatch.ITEM, now, now)
            ids = {c.tenant_id: workflow_id(str(c.tenant_id), dispatch.KIND, dispatch.ITEM) for c in both}
            globex_done = await result(client, ids[globex.tenant_id])
            acme_status = (await client.get_workflow_handle(ids[acme.tenant_id]).describe()).status
            assert acme_status == WorkflowExecutionStatus.RUNNING  # globex finished while acme still waits
            gate.set()
            acme_done = await result(client, ids[acme.tenant_id])
            assert (globex_done.delivered, globex_done.parked) == (0, 1)
            assert (acme_done.delivered, acme_done.parked) == (3, 0)
            refusing.refuse = False  # globex's next event goes through: the parked one stays parked
            [later] = await emit(worker, globex)
            await next_look()
            await start(globex, dispatch.ITEM, now, now)  # the same id runs again once the last run closed
            assert (await result(client, ids[globex.tenant_id])).delivered == 1
        assert sorted(set(order), key=order.index) == acme_events  # oldest first, the failing one retried in place
        assert flaky.made == acme_events
        assert await state(worker, globex) == {globex_events[0]: (False, "ConsumerRefused"), later: (True, None)}
        assert measured.values("horizon.outbox.events_parked") == [1]
        assert measured.values("horizon.outbox.events_delivered") == [4]
        assert len(measured.values("horizon.outbox.dispatch_lag")) == 1  # the starter's looks at pending events

    stack(tenants, scenario)


def test_an_outage_holds_the_tenant_s_events_in_place_until_the_limit(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = f"test-outbox-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(dispatch, "TASK_QUEUE", queue)
    monkeypatch.setattr(dispatch, "DELIVERY_RETRY", RetryPolicy(maximum_attempts=1))  # unsandboxed below
    monkeypatch.setattr(dispatch, "MAX_FAILED_RUNS", 2)

    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        first, second = await emit(worker, acme, 2)
        effects = Effects(worker)

        async def down_for_the_first(context: TenantContext, event: Event) -> None:
            if event.event_id == first:
                raise ConnectionError("a dependency is down")
            await effects.handle(context, event)

        client = await connect(load_settings())
        now = datetime.now(UTC)
        wid = workflow_id(str(acme.tenant_id), dispatch.KIND, dispatch.ITEM)
        consumers = [Consumer("tests.count_runs", TOPIC, down_for_the_first)]
        async with dispatcher(client, queue, worker, consumers, workflow_runner=UnsandboxedWorkflowRunner()):
            start = dispatch.dispatch_starter(api, client, grants())
            await start(acme, dispatch.ITEM, now, now)
            assert await result(client, wid) == dispatch.Dispatched(0, 0, 0)  # stopped: nothing parked or skipped
            assert await state(worker, acme) == {first: (False, None), second: (False, None)}
            await next_look()
            await start(acme, dispatch.ITEM, now, now)  # the second failed run reaches the limit
            assert await result(client, wid) == dispatch.Dispatched(1, 1, 0)
        assert await state(worker, acme) == {first: (False, "ConnectionError"), second: (True, None)}
        assert effects.made == [second]

    stack(tenants, scenario)


def test_a_runtime_deletes_only_delivered_events_and_sees_none_without_a_tenant(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        [pending] = await emit(worker, acme)
        async with worker.transaction(acme) as connection:
            gone = await connection.execute(text("DELETE FROM core.outbox"))
            assert gone.rowcount == 0  # pending: the restrictive policy keeps it
        async with worker.engine.connect() as connection:
            assert (await connection.execute(text("SELECT count(*) FROM core.outbox"))).scalar() == 0
        async with worker.transaction(acme) as connection:
            with pytest.raises(DBAPIError, match="permission denied"):
                await connection.execute(text("UPDATE core.outbox SET payload = '{}'"))
        assert pending in await state(worker, acme)

    stack(tenants, scenario)
