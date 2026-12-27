"""The daily purge of the records of expired tenant grants (issue #288, 08 §4.1), on a migrated throwaway database
and the local stack: rows written and removed by the worker's role in each tenant's context, started by the
scheduler. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest
from local_database import Connect
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from temporalio import activity
from temporalio.worker import Worker
from test_ingestion import grants, new_tenant, runtime

from horizon.core.db_roles import API, AUDITOR, INGEST, OWNER, WORKER
from horizon.core.grants import CLOCK_SKEW, TenantGrants
from horizon.core.schedules import run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect as connect_temporal
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows import grant_runs_purge as purge
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.idempotency_purge import EVERY, Purged, workflow_key
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns, StartedRuns
from horizon.entrypoints.scheduler import starters

pytestmark = pytest.mark.integration

HOUR = timedelta(hours=1)
Scenario = Callable[[UnitOfWork, UnitOfWork, list[TenantContext]], Awaitable[None]]


async def add_runs(work: UnitOfWork, context: TenantContext, count: int, *, expired: timedelta, chain: str) -> None:
    """`count` records of `context` whose grants expired `expired` ago (negative: still live)."""
    async with work.transaction(context) as connection:
        await connection.execute(
            text(
                "INSERT INTO platform.grant_runs (tenant_id, grant_digest, first_run_id, expires_at) "
                "SELECT :tenant, sha256(convert_to(:chain || n, 'UTF8')), :chain, "
                "now() - make_interval(secs => :expired) FROM generate_series(1, :count) AS n"
            ),
            {"tenant": context.tenant_id, "chain": chain, "expired": expired.total_seconds(), "count": count},
        )


async def chains(work: UnitOfWork, context: TenantContext) -> list[str]:
    async with work.transaction(context) as connection:
        found = await connection.execute(text("SELECT first_run_id FROM platform.grant_runs ORDER BY first_run_id"))
        return [row[0] for row in found]


async def set_due(api: UnitOfWork, due: datetime) -> None:
    async with api.engine.begin() as connection:
        await connection.execute(text("UPDATE core.due_work SET due_at = :due WHERE kind = :kind"), _kind(due=due))


def _kind(**values: object) -> dict[str, object]:
    return {"kind": purge.KIND, **values}


def stack(tenants: list[TenantContext], scenario: Scenario) -> None:
    """Runs `scenario` with the API's and the worker's database, and two tenants."""

    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        globex = await new_tenant(tenants, "globex")
        async with runtime(API) as (api_work, _), runtime(WORKER) as (worker_work, _):
            await scenario(api_work, worker_work, [acme, globex])

    asyncio.run(main())


def test_expired_rows_are_deleted_for_every_tenant_and_live_rows_stay(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        for context in both:
            await add_runs(worker, context, 3, expired=HOUR, chain="expired")
            await add_runs(worker, context, 2, expired=-HOUR, chain="live")
        for context in both:
            purged = await purge.purge_expired(worker, context)
            assert (purged.removed, purged.more) == (3, False)
        for context in both:
            assert await chains(worker, context) == ["live", "live"]

    stack(tenants, scenario)


def test_a_purge_leaves_other_tenants_rows(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        for context in both:
            await add_runs(worker, context, 2, expired=HOUR, chain="expired")
        assert (await purge.purge_expired(worker, acme)).removed == 2
        assert await chains(worker, globex) == ["expired", "expired"]

    stack(tenants, scenario)


def test_the_purge_deletes_in_bounded_batches_and_stops_after_its_limit(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        await add_runs(worker, acme, 25, expired=HOUR, chain="newer")
        await add_runs(worker, acme, 5, expired=2 * HOUR, chain="older")
        first = await purge.purge_expired(worker, acme, batch=10, max_batches=2)
        assert (first.removed, first.batches, first.more) == (20, 2, True)
        assert await chains(worker, acme) == ["newer"] * 10  # the oldest went first
        rest = await purge.purge_expired(worker, acme, batch=10)
        assert (rest.removed, rest.more) == (10, False)

    stack(tenants, scenario)


def test_a_row_that_just_expired_is_kept_for_the_clock_skew(migrated: str, tenants: list[TenantContext]) -> None:
    """A worker whose clock runs behind the database's may still accept a grant that just expired."""

    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        await add_runs(worker, acme, 1, expired=CLOCK_SKEW / 2, chain="just-expired")
        await add_runs(worker, acme, 1, expired=CLOCK_SKEW * 2, chain="expired")
        assert (await purge.purge_expired(worker, acme)).removed == 1
        assert await chains(worker, acme) == ["just-expired"]

    stack(tenants, scenario)


def test_the_database_refuses_to_delete_a_live_row(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        await add_runs(worker, acme, 1, expired=-HOUR, chain="live")
        await add_runs(worker, acme, 1, expired=HOUR, chain="expired")
        async with worker.transaction(acme) as connection:
            deleted = await connection.execute(text("DELETE FROM platform.grant_runs"))  # whatever a caller asks
        assert deleted.rowcount == 1
        assert await chains(worker, acme) == ["live"]

    stack(tenants, scenario)


def test_the_worker_may_not_change_a_row_or_write_due_work(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        for statement in (
            "UPDATE platform.grant_runs SET expires_at = now() WHERE tenant_id = :t",
            "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at) VALUES (:t, 'x', 'x', now())",
        ):
            with pytest.raises(ProgrammingError, match="permission denied"):
                async with worker.transaction(acme) as connection:
                    await connection.execute(text(statement), {"t": acme.tenant_id})
        with pytest.raises(DBAPIError, match="permission denied"):
            async with api.transaction(acme) as connection:  # the scheduler's role has no use for the records
                await connection.execute(text("SELECT 1 FROM platform.grant_runs"))

    stack(tenants, scenario)


def test_the_batch_query_reads_the_tenant_and_expiry_index(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        for context in both:  # many tenants' records, most of them live
            await add_runs(worker, context, 5_000, expired=-HOUR, chain="live")
            await add_runs(worker, context, 100, expired=HOUR, chain="expired")
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute("ANALYZE platform.grant_runs")
        finally:
            await owner.close()
        async with worker.transaction(both[0]) as connection:
            plan = await connection.execute(
                text("EXPLAIN " + str(purge._DELETE)),  # noqa: SLF001 - the statement the activity runs
                {"tenant_id": both[0].tenant_id, "skew": CLOCK_SKEW.total_seconds(), "batch": purge.BATCH},
            )
            assert "grant_runs_expiry" in "\n".join(row[0] for row in plan)

    stack(tenants, scenario)


def test_a_tenant_s_first_grant_schedules_its_purge_once(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        issuer, runs = grants(), GrantRuns.in_postgres(worker)

        async def due() -> list[tuple[object, ...]]:
            async with api.engine.connect() as connection:
                found = await connection.execute(
                    text("SELECT tenant_id, item_id, due_at, now() AS at FROM core.due_work WHERE kind = :kind"),
                    _kind(),
                )
                return [tuple(row) for row in found]

        assert await due() == []
        assert await runs.claim(acme, await issuer.issue(acme, workflow_id(str(acme.tenant_id), "test", "a")), "one")
        ((tenant, item, first_due, at),) = await due()  # globex ran nothing: it has no row
        assert (tenant, item) == (acme.tenant_id, purge.ITEM)
        assert isinstance(first_due, datetime) and isinstance(at, datetime)
        assert timedelta(hours=23) < first_due - at <= EVERY
        assert await runs.claim(acme, await issuer.issue(acme, workflow_id(str(acme.tenant_id), "test", "b")), "two")
        assert [row[2] for row in await due()] == [first_due]  # a later grant leaves the row as it is

    stack(tenants, scenario)


def test_a_grant_the_audit_worker_records_schedules_the_purge_too(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        async with runtime(AUDITOR) as (audit_work, _):
            await add_runs(audit_work, acme, 1, expired=HOUR, chain="audit")
            with pytest.raises(ProgrammingError, match="permission denied"):  # only the worker purges
                async with audit_work.transaction(acme) as connection:
                    await connection.execute(text("DELETE FROM platform.grant_runs"))
        async with api.engine.connect() as connection:
            found = await connection.execute(text("SELECT tenant_id FROM core.due_work WHERE kind = :kind"), _kind())
            assert [row[0] for row in found] == [acme.tenant_id]
        assert (await purge.purge_expired(worker, acme)).removed == 1

    stack(tenants, scenario)


@pytest.mark.parametrize("role", [API, INGEST])
def test_a_grant_a_starter_records_schedules_the_purge_too(
    role: str, migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme = both[0]
        grant = await grants().issue(acme, workflow_id(str(acme.tenant_id), "test", "a"), HOUR)
        async with runtime(role) as (starter_work, _):
            await StartedRuns.in_postgres(starter_work).record(acme, grant, "started")
        async with api.engine.connect() as connection:
            found = await connection.execute(text("SELECT tenant_id FROM core.due_work WHERE kind = :kind"), _kind())
            assert [row[0] for row in found] == [acme.tenant_id]
        assert (await purge.purge_expired(worker, acme)).removed == 0  # the grant is still live
        assert await chains(worker, acme) == ["started"]

    stack(tenants, scenario)


def test_no_role_may_run_the_trigger_s_function(migrated: str, connect: Connect) -> None:
    async def main() -> None:
        owner = await connect(OWNER, migrated)
        try:
            row = await owner.fetchrow(
                "SELECT has_function_privilege('public', oid, 'EXECUTE') AS anyone, "
                "has_function_privilege('api_rt', oid, 'EXECUTE') AS api, "
                "has_function_privilege('worker_rt', oid, 'EXECUTE') AS worker, prosecdef, proconfig "
                "FROM pg_proc WHERE oid = 'platform.grant_runs_due()'::regprocedure"
            )
        finally:
            await owner.close()
        assert row is not None
        assert (row["anyone"], row["api"], row["worker"], row["prosecdef"]) == (False, False, False, True)
        assert list(row["proconfig"]) == ["search_path=pg_catalog, pg_temp"]

    asyncio.run(main())


def test_a_record_is_written_for_a_tenant_that_is_gone(migrated: str, tenants: list[TenantContext]) -> None:
    """A run still going when its tenant is deleted: the record is kept, and no purge is scheduled."""

    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        gone = TenantContext(uuid.uuid4())
        await add_runs(worker, gone, 1, expired=-HOUR, chain="live")
        assert await chains(worker, gone) == ["live"]
        async with api.engine.connect() as connection:
            found = await connection.execute(text("SELECT count(*) FROM core.due_work WHERE kind = :kind"), _kind())
            assert found.scalar_one() == 0

    stack(tenants, scenario)


def test_the_scheduler_starts_each_tenant_s_purge_with_its_own_grant(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        for context in both:
            await add_runs(worker, context, 1, expired=HOUR, chain="expired")
        due = datetime(2026, 12, 15, 3, tzinfo=UTC)
        await set_due(api, due)
        issued: list[tuple[str, timedelta]] = []
        real = TenantGrants.issue

        async def spy(self: TenantGrants, context: TenantContext, wid: str, ttl: timedelta = HOUR) -> object:
            issued.append((wid, ttl))
            return await real(self, context, wid, ttl)

        monkeypatch.setattr(TenantGrants, "issue", spy)
        client = await connect_temporal(load_settings())
        kinds = {purge.KIND: starters(api, client, grants())[purge.KIND]}  # as the scheduler registers it
        expected = {workflow_id(str(c.tenant_id), purge.KIND, workflow_key(due)) for c in both}
        now = due + timedelta(days=2, hours=1)  # two days late: one start, due again the next day
        try:
            tick = await run_due(api.engine, kinds, now=now)
            assert (tick.started, tick.failed) == (2, 0)
            assert sorted(issued) == sorted((wid, purge.BUDGET) for wid in expected)
            for wid in expected:
                described = await client.get_workflow_handle(wid).describe()
                timeout = described.raw_description.execution_config.workflow_execution_timeout
                assert timeout.ToTimedelta() == purge.BUDGET  # it stops before its grant expires
            async with api.engine.connect() as connection:
                found = await connection.execute(text("SELECT due_at FROM core.due_work WHERE kind = :kind"), _kind())
                assert [row[0] for row in found] == [due + timedelta(days=3)] * 2
            again = await kinds[purge.KIND](both[0], purge.ITEM, due, now)  # a start repeated after a crash
            assert again == due + timedelta(days=3)
            assert await kinds[purge.KIND](both[0], "unknown", due, now) is None  # not a row this kind writes
        finally:
            for wid in expected:
                await client.get_workflow_handle(wid).terminate("test")

    stack(tenants, scenario)


def test_a_purge_workflow_deletes_the_tenant_s_expired_rows_on_a_worker(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = f"test-purge-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(purge, "TASK_QUEUE", queue)

    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        acme, globex = both
        for context in both:
            await add_runs(worker, context, 4, expired=HOUR, chain="expired")
        client = await connect_temporal(load_settings())
        due = datetime(2026, 12, 16, 3, tzinfo=UTC)
        async with Worker(
            client,
            task_queue=queue,
            workflows=[purge.GrantRunsPurgeWorkflow],
            activities=list(purge.purge_activities(worker)),
            interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(worker))],
        ):
            await purge.purge_starter(api, client, grants())(acme, purge.ITEM, due, due)
            wid = workflow_id(str(acme.tenant_id), purge.KIND, workflow_key(due))
            handle = client.get_workflow_handle(wid)
            assert await handle.result() == 4
            run_id = (await handle.describe()).run_id
        assert await chains(worker, acme) == [run_id]  # the record of the purge's own grant, still live
        assert await chains(worker, globex) == ["expired"] * 4

    stack(tenants, scenario)


def test_the_workflow_goes_on_while_more_is_left_up_to_its_limit(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = f"test-purge-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(purge, "TASK_QUEUE", queue)

    @activity.defn(name="grant_runs.purge")
    async def always_more(arg: purge.GrantRunsPurgeInput) -> Purged:
        return Purged(removed=1, batches=1, more=True)

    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        client = await connect_temporal(load_settings())
        due = datetime(2026, 12, 17, 3, tzinfo=UTC)
        async with Worker(client, task_queue=queue, workflows=[purge.GrantRunsPurgeWorkflow], activities=[always_more]):
            await purge.purge_starter(api, client, grants())(both[0], purge.ITEM, due, due)
            wid = workflow_id(str(both[0].tenant_id), purge.KIND, workflow_key(due))
            assert await client.get_workflow_handle(wid).result() == purge.MAX_ACTIVITIES

    stack(tenants, scenario)


def test_the_purge_records_counts_and_time_without_tenant_data(
    migrated: str, tenants: list[TenantContext], spans: InMemorySpanExporter
) -> None:
    async def scenario(api: UnitOfWork, worker: UnitOfWork, both: list[TenantContext]) -> None:
        await add_runs(worker, both[0], 3, expired=HOUR, chain="expired")
        await purge.purge_expired(worker, both[0])
        (span,) = [s for s in spans.get_finished_spans() if s.name == "grant_runs.purge"]
        attributes = dict(span.attributes or {})
        assert set(attributes) == {"grant_runs.removed", "grant_runs.batches", "grant_runs.seconds"}
        assert (attributes["grant_runs.removed"], attributes["grant_runs.batches"]) == (3, 1)

    stack(tenants, scenario)
