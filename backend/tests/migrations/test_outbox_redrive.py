"""Re-drive of parked outbox events (issue #303, 02-data-platform §5), on a migrated throwaway database: the
operator commands `outbox-redrive` and `outbox-parked` as the API's role, and what the dispatcher then delivers.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from conftest import Connect
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from temporalio.exceptions import ApplicationError
from test_ingestion import new_tenant, runtime
from test_outbox_dispatch import TOPIC, due_row, state

from horizon.core.db_roles import API, OWNER, WORKER
from horizon.core.outbox import Consumer, Event, first_delivery, write_event
from horizon.core.schedules import drop_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows import outbox_dispatch as dispatch
from horizon.entrypoints import admin

pytestmark = pytest.mark.integration

OTHER_TOPIC = "planning.plan_published"
SECRET = "synthetic-payload-marker"  # noqa: S105 - what must never reach the audit log or the output


async def emit(work: UnitOfWork, context: TenantContext, topic: str = TOPIC) -> uuid.UUID:
    event_id = uuid.uuid4()
    async with work.transaction(context) as connection:
        await write_event(connection, context, event_id, topic, {"note": SECRET})
    return event_id


async def parked(work: UnitOfWork, context: TenantContext, topic: str = TOPIC) -> uuid.UUID:
    event_id = await emit(work, context, topic)
    assert await dispatch.park_event(work, context, event_id, "ConsumerRefused")
    return event_id


async def two_tenants(tenants: list[TenantContext]) -> tuple[TenantContext, TenantContext]:
    return await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")


def redrive(context: TenantContext, *more: str) -> int:
    return admin.main(["outbox-redrive", "--tenant", str(context.tenant_id), *more])


async def audited(context: TenantContext) -> list[tuple[str, str, str, str, dict[str, object]]]:
    async with runtime(API) as (api, _), api.transaction(context) as connection:
        found = await connection.execute(
            text(
                "SELECT actor_type, actor_id, target_type, target_id, details FROM audit.events "
                "WHERE action = 'outbox.redriven' ORDER BY details ->> 'topic'"
            )
        )
        return [(row[0], row[1], row[2], row[3], row[4]) for row in found]


def test_a_redrive_makes_a_tenants_parked_events_pending_again_oldest_first(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def prepare() -> tuple[TenantContext, list[uuid.UUID]]:
        acme, _ = await two_tenants(tenants)
        async with runtime(WORKER) as (worker, _):
            made = [await emit(worker, acme) for _ in range(4)]
            for event_id in (made[2], made[0], made[1]):  # parked in another order than they were written
                await dispatch.park_event(worker, acme, event_id, "ConsumerRefused")
            async with worker.transaction(acme) as connection:
                await connection.execute(text("UPDATE core.outbox SET attempts = 12 WHERE parked_at IS NOT NULL"))
            assert await dispatch.pending_events(worker, acme) == [made[3]]
        return acme, made

    async def check(acme: TenantContext, made: list[uuid.UUID]) -> None:
        async with runtime(WORKER) as (worker, _):
            assert await dispatch.pending_events(worker, acme) == made  # before the newer pending one, too
            async with worker.transaction(acme) as connection:
                left = await connection.execute(text("SELECT DISTINCT attempts, failure, parked_at FROM core.outbox"))
                assert [tuple(row) for row in left] == [(0, None, None)]  # its retries start again

    acme, made = asyncio.run(prepare())
    assert redrive(acme) == 0
    asyncio.run(check(acme, made))


def test_a_redrive_of_one_topic_leaves_the_others_parked(migrated: str, tenants: list[TenantContext]) -> None:
    async def prepare() -> tuple[TenantContext, uuid.UUID, uuid.UUID]:
        acme, _ = await two_tenants(tenants)
        async with runtime(WORKER) as (worker, _):
            return acme, await parked(worker, acme), await parked(worker, acme, OTHER_TOPIC)

    async def check() -> None:
        async with runtime(WORKER) as (worker, _):
            assert await dispatch.pending_events(worker, acme) == [wanted]
            assert (await state(worker, acme))[other] == (False, "ConsumerRefused")

    acme, wanted, other = asyncio.run(prepare())
    assert redrive(acme, "--topic", TOPIC) == 0
    asyncio.run(check())


def test_a_redrive_leaves_delivered_events_and_other_tenants_alone(migrated: str, tenants: list[TenantContext]) -> None:
    async def prepare() -> tuple[TenantContext, TenantContext, uuid.UUID, uuid.UUID]:
        acme, globex = await two_tenants(tenants)
        async with runtime(WORKER) as (worker, _):
            delivered = await emit(worker, acme)
            assert await dispatch.deliver_event(worker, acme, delivered, [])
            await parked(worker, acme)
            return acme, globex, delivered, await parked(worker, globex)

    async def check() -> None:
        async with runtime(WORKER) as (worker, _):
            assert (await state(worker, acme))[delivered] == (True, None)
            assert await state(worker, globex) == {theirs: (False, "ConsumerRefused")}
        assert await audited(globex) == []

    acme, globex, delivered, theirs = asyncio.run(prepare())
    assert redrive(acme) == 0
    asyncio.run(check())


def test_a_redrive_makes_the_dispatcher_due(migrated: str, tenants: list[TenantContext]) -> None:
    async def prepare() -> tuple[TenantContext, TenantContext]:
        acme, globex = await two_tenants(tenants)
        async with runtime(API) as (api, _), runtime(WORKER) as (worker, _):
            for context in (acme, globex):
                await parked(worker, context)
                async with api.transaction(context) as connection:  # as the scheduler does with nothing pending
                    await drop_due(connection, context.tenant_id, dispatch.KIND, dispatch.ITEM)
        return acme, globex

    async def check() -> None:
        async with runtime(API) as (api, _):
            row = await due_row(api, acme)
            assert row is not None and row[1] is None
            async with api.engine.connect() as connection:
                assert (await connection.execute(text("SELECT now() >= :due"), {"due": row[0]})).scalar()
            assert await due_row(api, globex) is None

    acme, globex = asyncio.run(prepare())
    assert redrive(acme) == 0
    asyncio.run(check())


def test_a_redriven_event_has_one_effect_per_consumer(migrated: str, tenants: list[TenantContext]) -> None:
    effects: list[str] = []
    broken = [True]

    def consumer(work: UnitOfWork, name: str, *, breaks: bool) -> Consumer:
        async def handle(context: TenantContext, event: Event) -> None:
            if breaks and broken[0]:
                raise ApplicationError("refused", type="ConsumerRefused", non_retryable=True)
            async with work.transaction(context) as connection:
                if await first_delivery(connection, context, made, event):
                    effects.append(name)

        made = Consumer(name, TOPIC, handle)
        return made

    async def prepare() -> tuple[TenantContext, uuid.UUID]:
        acme, _ = await two_tenants(tenants)
        async with runtime(WORKER) as (worker, _):
            event_id = await emit(worker, acme)
            consumers = [consumer(worker, "tests.took_it", breaks=False), consumer(worker, "tests.broke", breaks=True)]
            with pytest.raises(ApplicationError):
                await dispatch.deliver_event(worker, acme, event_id, consumers)
            await dispatch.park_event(worker, acme, event_id, "ConsumerRefused")
            await dispatch.purge_delivered(worker, acme, keep=timedelta(0))  # parked for longer than the retention
        return acme, event_id

    async def check() -> None:
        async with runtime(WORKER) as (worker, _):
            consumers = [consumer(worker, "tests.took_it", breaks=False), consumer(worker, "tests.broke", breaks=True)]
            assert await dispatch.pending_events(worker, acme) == [event_id]
            assert await dispatch.deliver_event(worker, acme, event_id, consumers)
            assert await dispatch.pending_events(worker, acme) == []

    acme, event_id = asyncio.run(prepare())
    assert effects == ["tests.took_it"]
    broken[0] = False  # the cause is fixed
    assert redrive(acme) == 0
    asyncio.run(check())
    assert effects == ["tests.took_it", "tests.broke"]


def test_a_redrive_is_audited_per_topic_without_payloads(
    migrated: str, tenants: list[TenantContext], capsys: pytest.CaptureFixture[str]
) -> None:
    async def prepare() -> TenantContext:
        acme, _ = await two_tenants(tenants)
        async with runtime(WORKER) as (worker, _):
            for topic in (TOPIC, TOPIC, OTHER_TOPIC):
                await parked(worker, acme, topic)
        return acme

    acme = asyncio.run(prepare())
    assert redrive(acme) == 0
    who = ("operator", "outbox-redrive", "tenant", str(acme.tenant_id))
    events = asyncio.run(audited(acme))
    assert events == [(*who, {"topic": TOPIC, "count": 2}), (*who, {"topic": OTHER_TOPIC, "count": 1})]
    assert SECRET not in str(events) and SECRET not in capsys.readouterr().out


def test_a_redrive_of_nothing_is_not_audited(
    migrated: str, tenants: list[TenantContext], capsys: pytest.CaptureFixture[str]
) -> None:
    async def prepare() -> TenantContext:
        acme, _ = await two_tenants(tenants)
        async with runtime(WORKER) as (worker, _):
            await parked(worker, acme)
        return acme

    acme = asyncio.run(prepare())
    assert redrive(acme, "--topic", OTHER_TOPIC) == 0
    assert "no parked events" in capsys.readouterr().out
    assert asyncio.run(audited(acme)) == []


def test_parked_events_are_counted_per_tenant_without_reading_payloads(
    migrated: str, tenants: list[TenantContext], capsys: pytest.CaptureFixture[str]
) -> None:
    async def prepare() -> tuple[TenantContext, TenantContext]:
        acme, globex = await two_tenants(tenants)
        async with runtime(API) as (api, _), runtime(WORKER) as (worker, _):
            for _ in range(2):
                await parked(worker, acme)
            await emit(worker, acme)
            await emit(worker, globex)
            with pytest.raises(DBAPIError, match="permission denied"):  # the command's role cannot read one
                async with api.transaction(acme) as connection:
                    await connection.execute(text("SELECT payload FROM core.outbox"))
        return acme, globex

    acme, globex = asyncio.run(prepare())
    capsys.readouterr()
    assert admin.main(["outbox-parked", "--tenant", str(acme.tenant_id), "--tenant", str(globex.tenant_id)]) == 0
    assert capsys.readouterr().out.splitlines() == [f"{acme.tenant_id} 2", f"{globex.tenant_id} 0"]


def test_only_the_api_role_redrives_and_without_a_tenant_nothing_changes(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    call = text("SELECT * FROM core.redrive_outbox(NULL)")

    async def scenario() -> None:
        acme, _ = await two_tenants(tenants)
        async with runtime(API) as (api, _), runtime(WORKER) as (worker, _):
            event_id = await parked(worker, acme)
            with pytest.raises(DBAPIError, match="permission denied"):
                async with worker.transaction(acme) as connection:
                    await connection.execute(call)
            with pytest.raises(DBAPIError, match="no tenant is bound"):
                async with api.engine.connect() as connection:
                    await connection.execute(call)
            with pytest.raises(DBAPIError, match="permission denied"):  # only through the function
                async with api.transaction(acme) as connection:
                    await connection.execute(text("UPDATE core.outbox SET parked_at = NULL, failure = NULL"))
            assert await state(worker, acme) == {event_id: (False, "ConsumerRefused")}
        owner = await connect(OWNER, migrated)
        try:
            row = await owner.fetchrow(
                "SELECT has_function_privilege('public', oid, 'EXECUTE'), prosecdef, proconfig "
                "FROM pg_proc WHERE oid = 'core.redrive_outbox(text)'::regprocedure"
            )
        finally:
            await owner.close()
        assert row is not None
        assert (row[0], row[1], list(row[2])) == (False, True, ["search_path=pg_catalog, pg_temp"])

    asyncio.run(scenario())
