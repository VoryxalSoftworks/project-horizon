"""The daily seal and check of each tenant's audit log (issue #213, 08 §10): the scheduler starts it, the audit
worker runs it as `audit_rt`, and its metrics say when it last worked and what it found.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

import asyncpg
import pytest
from opentelemetry import metrics as otel_metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from temporalio import activity, workflow
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker
from test_audit_integrity import Connect, as_owner, insert
from test_ingestion import grants, new_tenant, runtime

from horizon.core.db_roles import API, AUDITOR
from horizon.core.schedules import run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect as connect_temporal
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints.scheduler import starters
from horizon.modules.audit import api as audit
from horizon.modules.audit.infrastructure.digests import DigestStore, digest_key
from horizon.modules.audit.workflows import daily_audit
from horizon.modules.audit.workflows.daily_audit import AuditInput, DailyAuditWorkflow

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ONE_DAY = timedelta(days=1)


class Measured:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.reader = InMemoryMetricReader()
        provider = MeterProvider(metric_readers=[self.reader])
        monkeypatch.setattr(otel_metrics, "get_meter", lambda name, *_, **__: provider.get_meter(name))

    def points(self, name: str) -> dict[str, float]:
        """The metric's values by the value of its one attribute."""
        data = self.reader.get_metrics_data()
        return {
            str(next(iter(point.attributes.values()))): point.value
            for resource in (data.resource_metrics if data else [])
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == name
            for point in metric.data.data_points
        }


async def daily_run(api: UnitOfWork, client: Client, tenant: TenantContext, day: date) -> int:
    """One due row through the scheduler, and the result of the workflow it starts."""
    due = datetime(day.year, day.month, day.day, 1, 15, tzinfo=UTC)
    async with api.engine.begin() as connection:
        await connection.execute(
            text("UPDATE core.due_work SET due_at = :due, leased_until = NULL WHERE tenant_id = :t AND kind = :kind"),
            {"due": due, "t": tenant.tenant_id, "kind": audit.AUDIT_KIND},
        )
    only = {audit.AUDIT_KIND: starters(api, client, grants())[audit.AUDIT_KIND]}
    tick = await run_due(api.engine, only, now=due + timedelta(minutes=1))
    assert (tick.started, tick.failed) == (1, 0)
    handle = client.get_workflow_handle(workflow_id(str(tenant.tenant_id), audit.AUDIT_KIND, day.isoformat()))
    return int(await asyncio.wait_for(handle.result(), 60))


def with_audit_worker(
    tenants: list[TenantContext], scenario: Callable[[UnitOfWork, Client, DigestStore, TenantContext], Awaitable[None]]
) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        client = await connect_temporal(load_settings())
        async with runtime(API) as (api, _), runtime(AUDITOR) as (work, storage):
            await audit.enroll(api, acme, now=datetime.now(UTC))
            digests = DigestStore(storage, lock_days=1)
            async with Worker(
                client,
                task_queue=audit.AUDIT_TASK_QUEUE,
                workflows=audit.WORKFLOWS,
                activities=audit.worker_activities(work, digests),
                interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))],
            ):
                await scenario(api, client, digests, acme)

    asyncio.run(main())


async def with_past_events(connect: Connect, database: str, tenant: TenantContext, *days_ago: int) -> list[Any]:
    """An event on each of those days, at noon; their ids."""
    noon = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    rows = [insert(tenant, noon - ago * ONE_DAY) for ago in days_ago]
    await as_owner(connect, database, tenant, *(statement for _, statement in rows))
    return [event_id for event_id, _ in rows]


def test_the_scheduler_s_run_seals_the_closed_days_and_says_when(
    migrated: str, connect: Connect, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    measured = Measured(monkeypatch)

    async def scenario(api: UnitOfWork, client: Client, digests: DigestStore, acme: TenantContext) -> None:
        await with_past_events(connect, migrated, acme, 4, 3)
        started = datetime.now(UTC)
        assert await daily_run(api, client, acme, date(2026, 12, 17)) == 0

        last = (started - timedelta(hours=1)).date() - ONE_DAY
        stored = await digests.read(acme.tenant_id, last)
        assert stored is not None and stored.chain is not None  # yesterday, without events, is sealed too
        first = await digests.read(acme.tenant_id, started.date() - 4 * ONE_DAY)
        assert first is not None and first.chain is not None and first.chain.count == 1
        for name in ("seal", "check"):
            [(tenant, at)] = measured.points(f"horizon.audit.{name}.last_success").items()
            assert tenant == str(acme.tenant_id) and at >= started.timestamp()
        assert set(measured.points("horizon.audit.check.findings").values()) == {0}  # each kind starts at 0
        async with api.engine.connect() as connection:
            due = (
                await connection.execute(
                    text("SELECT due_at FROM core.due_work WHERE tenant_id = :t AND kind = :kind"),
                    {"t": acme.tenant_id, "kind": audit.AUDIT_KIND},
                )
            ).scalar_one()
        assert due == datetime(2026, 12, 18, 1, 15, tzinfo=UTC)

    with_audit_worker(tenants, scenario)


def test_a_changed_event_is_counted_by_the_next_daily_check(
    migrated: str, connect: Connect, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    measured = Measured(monkeypatch)

    async def scenario(api: UnitOfWork, client: Client, digests: DigestStore, acme: TenantContext) -> None:
        [event_id] = await with_past_events(connect, migrated, acme, 3)
        assert await daily_run(api, client, acme, date(2026, 12, 17)) == 0
        change = f"UPDATE audit.events SET details = '{{\"rows\": 2}}' WHERE id = '{event_id}'"  # noqa: S608
        await as_owner(connect, migrated, acme, change)
        assert await daily_run(api, client, acme, date(2026, 12, 18)) == 1
        found = measured.points("horizon.audit.check.findings")
        assert found.pop("changed") == 1 and set(found.values()) == {0}

    with_audit_worker(tenants, scenario)


def test_a_digest_that_is_not_one_fails_the_run_and_is_still_named(
    migrated: str, connect: Connect, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    measured = Measured(monkeypatch)

    async def scenario(api: UnitOfWork, client: Client, digests: DigestStore, acme: TenantContext) -> None:
        await with_past_events(connect, migrated, acme, 3)
        day = datetime.now(UTC).date() - 3 * ONE_DAY
        await digests._storage.put_locked(
            digest_key(acme.tenant_id, day),
            b"not a digest",
            content_type="application/json",
            retain_until=datetime.now(UTC) + ONE_DAY,
        )
        with pytest.raises(WorkflowFailureError):
            await daily_run(api, client, acme, date(2026, 12, 17))
        assert measured.points("horizon.audit.seal.last_success") == {}  # the missing-seal alert comes from this
        assert measured.points("horizon.audit.check.findings")["chain"] == 1

    with_audit_worker(tenants, scenario)


def test_the_audit_worker_writes_only_which_run_a_grant_drives(migrated: str, tenants: list[TenantContext]) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        async with runtime(AUDITOR) as (work, _):
            for statement in (
                "SELECT 1 FROM core.due_work",
                "DELETE FROM platform.grant_runs",
                "DELETE FROM audit.events",
            ):
                with pytest.raises(ProgrammingError) as refused:
                    async with work.transaction(acme) as connection:
                        await connection.execute(text(statement))
                assert isinstance(refused.value.orig.__cause__, asyncpg.InsufficientPrivilegeError)  # type: ignore[union-attr]

    asyncio.run(main())


@workflow.defn(name=audit.AUDIT_KIND)
class RunFromBefore(DailyAuditWorkflow):
    """The workflow as it was before issue #498, to have the history of a run that a deploy finds under way."""

    @workflow.run
    async def run(self, arg: AuditInput) -> int:
        failed: ActivityError | None = None
        try:
            await self._activity(daily_audit.SEAL, arg)
        except ActivityError as error:
            failed = error
        found = await self._activity(daily_audit.CHECK, arg)
        if workflow.patched("audit-months"):
            try:
                await workflow.execute_activity(
                    daily_audit.DROP_MONTH,
                    arg,
                    result_type=str,
                    start_to_close_timeout=timedelta(minutes=1),
                    schedule_to_close_timeout=daily_audit.DROP_WINDOW,
                    retry_policy=daily_audit.RETRY_POLICY,
                )
            except ActivityError as error:
                failed = failed or error
        if failed is not None:
            raise failed
        return found


@pytest.mark.parametrize("broken", [None, daily_audit.SEAL, daily_audit.CHECK])
def test_a_run_from_before_the_addresses_goes_on_as_it_began(
    broken: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def answer(name: str, value: object) -> Callable[..., object]:
        @activity.defn(name=name)
        async def step(arg: AuditInput) -> object:
            if name == broken:
                raise ApplicationError("broken", non_retryable=True)
            return value

        return step

    async def main() -> None:
        client, queue = await connect_temporal(load_settings()), f"before-{uuid4()}"
        steps = {daily_audit.SEAL: 1, daily_audit.CHECK: 0, daily_audit.DROP_MONTH: "none"}
        async with Worker(
            client,
            task_queue=queue,
            workflows=[RunFromBefore],
            activities=[answer(name, value) for name, value in steps.items()],
            workflow_runner=UnsandboxedWorkflowRunner(),
        ):
            tenant = TenantContext(uuid4())
            run_id = workflow_id(str(tenant.tenant_id), audit.AUDIT_KIND, "2026-12-17")
            arg = AuditInput(grant=await grants().issue(tenant, run_id, timedelta(minutes=5)))
            run = await client.start_workflow(audit.AUDIT_KIND, arg, id=run_id, task_queue=queue)
            if broken is None:
                await run.result()
            else:
                with pytest.raises(WorkflowFailureError):
                    await run.result()
        replayer = Replayer(workflows=[DailyAuditWorkflow], data_converter=client.data_converter)
        await replayer.replay_workflow(await run.fetch_history())

    asyncio.run(main())
