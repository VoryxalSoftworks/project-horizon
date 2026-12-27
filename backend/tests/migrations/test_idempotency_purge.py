"""The daily purge of expired idempotency keys (issue #186, 09-api-design §3.4), on a migrated throwaway database
and the local stack: keys written as the API, removed by the worker's role in each tenant's context, started by
the scheduler. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from local_database import Connect
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from temporalio.worker import Worker
from test_ingestion import grants, new_tenant, runtime

from horizon.core.db_roles import API, OWNER, WORKER
from horizon.core.http.idempotency import TTL, IdempotentRequest
from horizon.core.http.identity import RequestIdentity
from horizon.core.schedules import run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows import idempotency_purge as purge
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns

pytestmark = pytest.mark.integration

HOURS = 3600


async def add_keys(work: UnitOfWork, context: TenantContext, count: int, *, age_hours: float, prefix: str) -> None:
    """`count` keys of `context`, written `age_hours` ago, as the API writes them."""
    async with work.transaction(context) as connection:
        await connection.execute(
            text(
                "INSERT INTO platform.idempotency_keys (tenant_id, key, request_hash, created_at) "
                "SELECT :tenant, :prefix || n, :hash, now() - make_interval(secs => :age) "
                "FROM generate_series(1, :count) AS n"
            ),
            {
                "tenant": context.tenant_id,
                "prefix": prefix,
                "hash": hashlib.sha256(b"r").digest(),
                "age": age_hours * HOURS,
                "count": count,
            },
        )


async def keys(work: UnitOfWork, context: TenantContext) -> list[str]:
    async with work.transaction(context) as connection:
        found = await connection.execute(text("SELECT key FROM platform.idempotency_keys ORDER BY key"))
        return [row[0] for row in found]


def stack(
    tenants: list[TenantContext], scenario: Callable[[UnitOfWork, UnitOfWork, list[TenantContext]], Awaitable[None]]
) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        globex = await new_tenant(tenants, "globex")
        async with runtime(API) as (api_work, _), runtime(WORKER) as (worker_work, _):
            await scenario(api_work, worker_work, [acme, globex])

    asyncio.run(main())


def take(context: TenantContext, key: str) -> IdempotentRequest:
    return IdempotentRequest(identity=RequestIdentity(context, "user-1"), key=key, request_hash=b"h" * 32)


def test_expired_keys_are_removed_for_every_tenant_and_live_keys_stay(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        for context in both:
            await add_keys(api, context, 3, age_hours=25, prefix="old-")
            await add_keys(api, context, 2, age_hours=1, prefix="new-")
        for context in both:
            purged = await purge.purge_expired(worker, context)
            assert (purged.removed, purged.more) == (3, False)
        for context in both:
            assert await keys(api, context) == ["new-1", "new-2"]

    stack(tenants, scenario)


def test_the_purge_deletes_in_bounded_batches_and_stops_after_its_limit(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        await add_keys(api, acme, 2_500, age_hours=30, prefix="k")
        await add_keys(api, globex, 10, age_hours=30, prefix="g")
        first = await purge.purge_expired(worker, acme, batch=1_000, max_batches=2)
        assert (first.removed, first.batches, first.more) == (2_000, 2, True)
        rest = await purge.purge_expired(worker, acme, batch=1_000)
        assert (rest.removed, rest.batches, rest.more) == (500, 2, False)  # ends on an empty batch
        assert len(await keys(api, globex)) == 10  # another tenant's keys are not this context's

    stack(tenants, scenario)


def test_a_key_taken_over_during_the_purge_is_kept(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        await add_keys(api, acme, 2, age_hours=25, prefix="key-")
        async with api.transaction(acme) as connection:  # a request takes key-1 over and has not committed yet
            assert await take(acme, "key-1")._take(connection, {"tenant_id": acme.tenant_id, "key": "key-1"})
            purging = asyncio.create_task(purge.purge_expired(worker, acme))
            await asyncio.sleep(0.5)  # the purge waits for the request's row
            assert not purging.done()
        purged = await purging  # the request committed: key-1 is live again
        assert purged.removed == 1  # key-2
        assert await keys(api, acme) == ["key-1"]
        assert (await purge.purge_expired(worker, acme)).removed == 0  # taken over: live for another day

    stack(tenants, scenario)


def test_the_worker_may_only_read_and_delete_keys(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        for statement in (
            "INSERT INTO platform.idempotency_keys (tenant_id, key, request_hash) VALUES (:t, 'x', :h)",
            "UPDATE platform.idempotency_keys SET created_at = now() WHERE tenant_id = :t",
        ):
            with pytest.raises(ProgrammingError, match="permission denied"):
                async with worker.transaction(acme) as connection:
                    await connection.execute(text(statement), {"t": acme.tenant_id, "h": b"h" * 32})

    stack(tenants, scenario)


def test_the_batch_query_reads_the_tenant_and_time_index(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        for context in both:  # a table with many tenants' keys, most of them live
            await add_keys(api, context, 5_000, age_hours=1, prefix="live-")
            await add_keys(api, context, 200, age_hours=30, prefix="old-")
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute("ANALYZE platform.idempotency_keys")
        finally:
            await owner.close()
        async with worker.transaction(acme) as connection:
            plan = await connection.execute(
                text("EXPLAIN " + str(purge._DELETE)),  # noqa: SLF001 - the statement the activity runs
                {"tenant_id": acme.tenant_id, "ttl": TTL.total_seconds(), "batch": purge.BATCH},
            )
            assert "ix_idempotency_keys_tenant_created" in "\n".join(row[0] for row in plan)
            plan = await connection.execute(
                text("EXPLAIN " + str(purge._EXPIRED)),  # noqa: SLF001 - the scheduler's daily check
                {"tenant_id": acme.tenant_id, "ttl": TTL.total_seconds()},
            )
            assert "ix_idempotency_keys_tenant_created" in "\n".join(row[0] for row in plan)

    stack(tenants, scenario)


def test_a_taken_key_schedules_its_tenant_s_purge_once(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        for key in ("a", "b"):
            async with api.transaction(acme) as connection:
                assert await take(acme, key)._take(connection, {"tenant_id": acme.tenant_id, "key": key})
        async with api.engine.connect() as connection:
            rows = (
                await connection.execute(
                    text("SELECT tenant_id, kind, item_id, due_at, now() AS at FROM core.due_work")
                )
            ).all()
        assert [(row.tenant_id, row.kind, row.item_id) for row in rows] == [(acme.tenant_id, purge.KIND, purge.ITEM)]
        assert timedelta(hours=23) < rows[0].due_at - rows[0].at <= timedelta(hours=24)

    stack(tenants, scenario)


def test_a_rolled_back_create_schedules_nothing(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        with pytest.raises(RuntimeError):
            async with api.transaction(acme) as connection:
                await take(acme, "a")._take(connection, {"tenant_id": acme.tenant_id, "key": "a"})
                raise RuntimeError("the create failed")
        async with api.engine.connect() as connection:
            assert (await connection.execute(text("SELECT count(*) FROM core.due_work"))).scalar() == 0

    stack(tenants, scenario)


def test_the_scheduler_starts_a_purge_only_for_a_tenant_with_expired_keys(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        for context in both:
            async with api.transaction(context) as connection:
                await take(context, "live")._take(connection, {"tenant_id": context.tenant_id, "key": "live"})
        await add_keys(api, acme, 1, age_hours=30, prefix="old-")
        due = datetime(2026, 12, 15, 3, tzinfo=UTC)
        async with api.engine.begin() as connection:
            await connection.execute(text("UPDATE core.due_work SET due_at = :due"), {"due": due})
        issuer = grants()
        issued: list[tuple[str, timedelta]] = []
        real = type(issuer).issue

        async def spy(self: Any, context: TenantContext, wid: str, ttl: timedelta = timedelta(hours=24)) -> Any:  # noqa: ANN401
            issued.append((wid, ttl))
            return await real(self, context, wid, ttl)

        monkeypatch.setattr(type(issuer), "issue", spy)
        client = await connect(load_settings())
        now = due + timedelta(days=2, hours=1)  # two days late: one start, due again the next day
        tick = await run_due(api.engine, {purge.KIND: purge.purge_starter(api, client, issuer)}, now=now)
        expected = workflow_id(str(acme.tenant_id), purge.KIND, purge.workflow_key(due))
        handle = client.get_workflow_handle(expected)
        try:
            assert tick.started == 2
            assert issued == [(expected, purge.BUDGET)]  # globex has no expired key: nothing started
            assert (await handle.describe()).id == expected
            async with api.engine.connect() as connection:
                found = await connection.execute(
                    text("SELECT DISTINCT due_at FROM core.due_work WHERE kind = :kind"), {"kind": purge.KIND}
                )
                assert [row[0] for row in found] == [due + timedelta(days=3)]
            again = await purge.purge_starter(api, client, issuer)(acme, purge.ITEM, due, now)  # a repeated start
            assert again == due + timedelta(days=3)
        finally:
            await handle.terminate("test")

    stack(tenants, scenario)


def test_each_tenant_with_expired_keys_gets_its_own_purge_and_grant(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        for context in both:
            async with api.transaction(context) as connection:
                await take(context, "live")._take(connection, {"tenant_id": context.tenant_id, "key": "live"})
            await add_keys(api, context, 2, age_hours=30, prefix="old-")
        due = datetime(2026, 12, 15, 3, tzinfo=UTC)
        async with api.engine.begin() as connection:
            await connection.execute(text("UPDATE core.due_work SET due_at = :due"), {"due": due})
        issuer = grants()
        issued: list[tuple[str, timedelta]] = []
        real = type(issuer).issue

        async def spy(self: Any, context: TenantContext, wid: str, ttl: timedelta = timedelta(hours=24)) -> Any:  # noqa: ANN401
            issued.append((wid, ttl))
            return await real(self, context, wid, ttl)

        monkeypatch.setattr(type(issuer), "issue", spy)
        client = await connect(load_settings())
        kinds = {purge.KIND: purge.purge_starter(api, client, issuer)}
        await run_due(api.engine, kinds, now=due + timedelta(minutes=1))
        expected = {workflow_id(str(c.tenant_id), purge.KIND, purge.workflow_key(due)) for c in both}
        try:
            assert sorted(issued) == sorted((wid, purge.BUDGET) for wid in expected)
            for wid in expected:
                described = await client.get_workflow_handle(wid).describe()
                timeout = described.raw_description.execution_config.workflow_execution_timeout
                assert timeout.ToTimedelta() == purge.BUDGET  # it stops before its grant expires
        finally:
            for wid in expected:
                await client.get_workflow_handle(wid).terminate("test")

    stack(tenants, scenario)


def test_a_released_key_is_purged_at_once(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        await add_keys(api, acme, 1, age_hours=1, prefix="failed-")
        async with api.transaction(acme) as connection:  # a create that answered 5xx releases its key
            await connection.execute(text("UPDATE platform.idempotency_keys SET created_at = '-infinity'"))
        assert (await purge.purge_expired(worker, acme)).removed == 1

    stack(tenants, scenario)


def test_a_purge_workflow_removes_the_tenant_s_expired_keys_on_a_worker(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = f"test-purge-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(purge, "TASK_QUEUE", queue)

    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        for context in both:
            await add_keys(api, context, 4, age_hours=30, prefix="old-")
        client = await connect(load_settings())
        due = datetime(2026, 12, 16, 3, tzinfo=UTC)
        async with Worker(
            client,
            task_queue=queue,
            workflows=[purge.IdempotencyPurgeWorkflow],
            activities=list(purge.purge_activities(worker)),
            interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(worker))],
        ):
            await purge.purge_starter(api, client, grants())(acme, purge.ITEM, due, due)
            handle = client.get_workflow_handle(workflow_id(str(acme.tenant_id), purge.KIND, purge.workflow_key(due)))
            assert await handle.result() == 4
        assert await keys(api, acme) == []
        assert len(await keys(api, globex)) == 4

    stack(tenants, scenario)


def test_the_purge_records_counts_and_time_without_tenant_data(
    migrated: str, tenants: list[TenantContext], spans: InMemorySpanExporter
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        await add_keys(api, acme, 3, age_hours=30, prefix="old-")
        await purge.purge_expired(worker, acme)
        (span,) = [s for s in spans.get_finished_spans() if s.name == "idempotency.purge"]
        attributes = dict(span.attributes or {})
        assert attributes["idempotency.removed"] == 3
        assert attributes["idempotency.batches"] == 2
        assert isinstance(attributes["idempotency.seconds"], float)
        assert set(attributes) == {"idempotency.removed", "idempotency.batches", "idempotency.seconds"}
        assert all(str(acme.tenant_id) not in str(value) for value in attributes.values())

    stack(tenants, scenario)


def test_a_key_held_too_long_ends_the_purge_without_failing_it(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(purge, "LOCK_WAIT", timedelta(milliseconds=200))

    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        await add_keys(api, acme, 1, age_hours=25, prefix="key-")
        async with api.transaction(acme) as connection:
            assert await take(acme, "key-1")._take(connection, {"tenant_id": acme.tenant_id, "key": "key-1"})
            purged = await purge.purge_expired(worker, acme)
        assert (purged.removed, purged.more) == (0, False)
        assert await keys(api, acme) == ["key-1"]

    stack(tenants, scenario)
