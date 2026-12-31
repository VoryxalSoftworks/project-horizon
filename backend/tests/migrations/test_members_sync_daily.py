"""The daily comparison of members through the scheduler and the identity worker (issue #511), on a migrated throwaway
database with the identity provider in memory, and the enrolment of new and existing tenants.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from alembic import command
from members_support import InMemoryDirectory
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError
from temporalio.exceptions import ApplicationError, ApplicationErrorCategory
from temporalio.testing import ActivityEnvironment
from temporalio.worker import Worker
from test_daily_audit import Measured
from test_ingestion import grants, new_tenant, runtime
from test_member_changes import Tenant
from test_members_sync import join, listed
from test_migrations import alembic_config

from horizon.core.db_roles import API, IDENTITY, OWNER
from horizon.core.schedules import run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect as connect_temporal
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TenantScoped, workflow_id
from horizon.core.workflows.interceptor import TenantGrantInterceptor
from horizon.core.workflows.runs import GrantRuns
from horizon.entrypoints import admin
from horizon.entrypoints.scheduler import WHILE_CLOSED, starters
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.domain.members_sync import next_sync, sync_day
from horizon.modules.tenancy.workflows import members_sync_activities as activities
from horizon.modules.tenancy.workflows.members_sync import COMPARE

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

NOON = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
RUNS, ADMINS_LOST = "horizon.members_sync.runs", "horizon.members_sync.admins_lost"


async def due_of(tenant: Tenant) -> datetime | None:
    async with tenant.api.engine.connect() as connection:
        query = text("SELECT due_at FROM core.due_work WHERE tenant_id = :t AND kind = 'members-sync'")
        due: datetime | None = (await connection.execute(query, {"t": tenant.context.tenant_id})).scalar_one_or_none()
        return due


async def start_due(client: Client, tenant: Tenant, now: datetime) -> None:
    only = {tenancy.SYNC_KIND: starters(tenant.api, client, grants())[tenancy.SYNC_KIND]}
    tick = await run_due(tenant.api.engine, only, now=now)
    assert tick.failed == 0


def run_of(client: Client, tenant: Tenant, due: datetime):  # noqa: ANN201
    id_ = workflow_id(str(tenant.context.tenant_id), tenancy.SYNC_KIND, sync_day(due).isoformat())
    return client.get_workflow_handle(id_)


def with_worker(
    tenants: list[TenantContext],
    scenario: Callable[[Client, Tenant, Tenant], Awaitable[None]],
    *,
    compare: Callable[..., Any] | None = None,
) -> None:
    """Two enrolled tenants and the identity worker, whose comparison `compare` replaces."""

    async def main() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        directory = InMemoryDirectory(acme.tenant_id, globex.tenant_id)
        client = await connect_temporal(load_settings())
        async with runtime(API) as (api, _), runtime(IDENTITY) as (work, _):
            for each in (acme, globex):
                await tenancy.enroll_members_sync(api, each, now=NOON)
            made = [*tenancy.member_activities(work, directory), *tenancy.members_sync_activities(work, directory)]
            async with Worker(
                client,
                task_queue=tenancy.IDENTITY_TASK_QUEUE,
                workflows=tenancy.WORKFLOWS,
                activities=made if compare is None else [compare, made[-1]],
                interceptors=[TenantGrantInterceptor(grants(), GrantRuns.in_postgres(work))],
            ):
                await scenario(client, Tenant(api, work, acme, directory), Tenant(api, work, globex, directory))

    asyncio.run(main())


def test_the_scheduler_compares_each_tenant_once_a_day(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    measured = Measured(monkeypatch)

    async def scenario(client: Client, acme: Tenant, globex: Tenant) -> None:
        user = join(acme, "ana", "tenant-admin")
        first = {each: next_sync(each.context.tenant_id, NOON) for each in (acme, globex)}
        assert {each: await due_of(each) for each in first} == first
        await start_due(client, acme, NOON)  # nothing is due yet
        now = max(first.values())
        await start_due(client, acme, now)
        assert await asyncio.wait_for(run_of(client, acme, first[acme]).result(), 60) == "corrected"
        assert await asyncio.wait_for(run_of(client, globex, first[globex]).result(), 60) == "unchanged"
        assert (await listed(acme))[str(user.id)].roles == {"tenant-admin"}
        assert await due_of(acme) == next_sync(acme.context.tenant_id, now)

        user.roles = {"viewer"}
        await start_due(client, acme, now + timedelta(days=1))
        assert await asyncio.wait_for(run_of(client, acme, first[acme] + timedelta(days=1)).result(), 60) == "corrected"
        assert (await listed(acme))[str(user.id)].roles == {"viewer"}
        await asyncio.wait_for(run_of(client, globex, first[globex] + timedelta(days=1)).result(), 60)
        assert measured.points(RUNS) == {"corrected": 2, "unchanged": 2, "closed": 0, "refused": 0, "failed": 0}

        history = await run_of(client, acme, first[acme]).fetch_history()
        shown = json.dumps(history.to_json_dict())  # payloads are encrypted; ids, types and failures are not
        assert "example.test" not in shown and str(user.id) not in shown

    with_worker(tenants, scenario)


def test_one_failed_tenant_leaves_the_others(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(client: Client, acme: Tenant, globex: Tenant) -> None:
        join(acme, "ana", "viewer")
        theirs = join(globex, "bia", "viewer")
        count = acme.directory.count_members
        tried = 0

        async def count_members(organization_id: str) -> int:
            nonlocal tried
            if organization_id == f"kc-{acme.context.tenant_id}":
                tried += 1
                raise tenancy.IdentityProviderUnavailable("down for this one")
            return await count(organization_id)

        monkeypatch.setattr(acme.directory, "count_members", count_members)
        due = {each: next_sync(each.context.tenant_id, NOON) for each in (acme, globex)}
        await start_due(client, acme, max(due.values()))
        assert await asyncio.wait_for(run_of(client, globex, due[globex]).result(), 60) == "corrected"
        assert set(await listed(globex)) == {str(theirs.id)}
        assert await listed(acme) == {} and tried >= 1

        monkeypatch.setattr(acme.directory, "count_members", count)  # its own retries get past it
        assert await asyncio.wait_for(run_of(client, acme, due[acme]).result(), 60) == "corrected"

    with_worker(tenants, scenario)


def test_a_day_that_could_not_be_compared_fails_and_is_counted(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    measured = Measured(monkeypatch)

    @activity.defn(name=COMPARE)
    async def never(_arg: TenantScoped) -> str:
        raise ApplicationError("given up", non_retryable=True)  # as after the 2 hours

    async def scenario(client: Client, acme: Tenant, _: Tenant) -> None:
        due = next_sync(acme.context.tenant_id, NOON)
        await start_due(client, acme, due)
        with pytest.raises(WorkflowFailureError):
            await asyncio.wait_for(run_of(client, acme, due).result(), 60)
        assert measured.points(RUNS)["failed"] >= 1

    with_worker(tenants, scenario, compare=never)


def test_a_refusal_and_a_lost_admin_are_counted(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    measured = Measured(monkeypatch)

    def counted(name: str) -> list[float]:
        data = measured.reader.get_metrics_data()
        assert data is not None
        metrics = [m for r in data.resource_metrics for s in r.scope_metrics for m in s.metrics if m.name == name]
        return [point.value for metric in metrics for point in metric.data.data_points]  # type: ignore[union-attr]

    async def scenario(client: Client, acme: Tenant, _: Tenant) -> None:
        del client
        made = activities.MembersSyncActivities(acme.work, acme.directory)
        user = join(acme, "ana", "tenant-admin")

        async def compare() -> activities.Outcome:
            return await ActivityEnvironment().run(made._compare, acme.context)

        assert await compare() is activities.Outcome.CORRECTED
        user.roles = {"viewer"}
        assert counted(ADMINS_LOST) == [0]
        assert await compare() is activities.Outcome.CORRECTED
        assert counted(ADMINS_LOST) == [1]
        user.organizations.clear()
        assert await compare() is activities.Outcome.REFUSED
        assert measured.points(RUNS)["refused"] == 1 and len(await listed(acme)) == 1

    with_worker(tenants, scenario)
    assert "example.test" not in caplog.text


def test_a_comparison_leaves_room_for_changes(migrated: str, tenants: list[TenantContext]) -> None:
    """More than two at once give their slot back and say when to come again."""

    async def scenario(client: Client, acme: Tenant, _: Tenant) -> None:
        del client
        made = activities.MembersSyncActivities(acme.work, acme.directory)
        go_on = asyncio.Event()

        async def waits(_context: TenantContext) -> activities.Outcome:
            await go_on.wait()
            return activities.Outcome.UNCHANGED

        made._compare = waits  # type: ignore[method-assign]
        with pytest.MonkeyPatch.context() as patched:
            patched.setattr(activities, "_tenant", lambda: acme.context)
            arg: Any = None
            running = [asyncio.create_task(made.compare(arg)) for _ in range(activities.COMPARED_AT_ONCE)]
            await asyncio.sleep(0)
            with pytest.raises(ApplicationError) as refused:
                await made.compare(arg)
            assert refused.value.type == activities.BUSY and not refused.value.non_retryable
            assert refused.value.category is ApplicationErrorCategory.BENIGN
            assert refused.value.next_retry_delay is not None
            assert timedelta(minutes=1) <= refused.value.next_retry_delay <= timedelta(minutes=5)
            go_on.set()
            assert await asyncio.gather(*running) == ["unchanged"] * activities.COMPARED_AT_ONCE
            assert await made.compare(arg) == "unchanged"  # there is room again

    with_worker(tenants, scenario)


def test_the_command_enrols_a_tenant(migrated: str, tenants: list[TenantContext]) -> None:
    acme = asyncio.run(new_tenant(tenants, "acme"))
    before = datetime.now(UTC)
    assert admin.main(["members-sync-enroll", "--tenant", str(acme.tenant_id)]) == 0

    async def main() -> None:
        async with runtime(API) as (api, _):
            due = await due_of(Tenant(api, api, acme, InMemoryDirectory()))
            assert due in {next_sync(acme.tenant_id, before), next_sync(acme.tenant_id, datetime.now(UTC))}

    asyncio.run(main())


def test_the_migration_enrols_the_tenants_that_exist(
    migrated: str, tenants: list[TenantContext], connect: Callable[..., Any]
) -> None:
    found = [asyncio.run(new_tenant(tenants, slug)).tenant_id for slug in ("acme", "globex", "leaving", "erased")]
    command.downgrade(alembic_config(), "6b9e2d4f7a18")

    async def owner(*statements: str) -> list[Any]:
        connection = await connect(OWNER, migrated)
        try:
            return [await connection.fetch(statement) for statement in statements]
        finally:
            await connection.close()

    asyncio.run(
        owner(
            "ALTER TABLE tenancy.tenants DISABLE TRIGGER USER",
            "ALTER TABLE tenancy.tenants NO FORCE ROW LEVEL SECURITY",
            f"UPDATE tenancy.tenants SET status = 'closing' WHERE id = '{found[2]}'",  # noqa: S608
            f"UPDATE tenancy.tenants SET status = 'erased' WHERE id = '{found[3]}'",  # noqa: S608
            "ALTER TABLE tenancy.tenants FORCE ROW LEVEL SECURITY",
            "ALTER TABLE tenancy.tenants ENABLE TRIGGER USER",
        )
    )
    command.upgrade(alembic_config(), "head")

    rows, forced = asyncio.run(
        owner(
            "SELECT tenant_id, due_at, now() AS at FROM core.due_work WHERE kind = 'members-sync'",
            "SELECT relforcerowsecurity FROM pg_class WHERE oid = 'tenancy.tenants'::regclass",
        )
    )
    assert forced[0][0] is True
    assert {UUID(str(row["tenant_id"])) for row in rows} == set(found[:3])
    for row in rows:  # the second that the scheduler goes on with, from the next day
        opens = (row["at"].astimezone(UTC) + timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        assert row["due_at"] == next_sync(UUID(str(row["tenant_id"])), opens)


def test_a_closed_tenant_is_not_compared() -> None:
    assert tenancy.SYNC_KIND not in WHILE_CLOSED


@pytest.mark.parametrize("fails", ["look_again", "tidy_groups"])
def test_what_fails_after_the_comparison_does_not_cost_the_rest(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    made: list[str] = []

    def standing_in(name: str) -> None:
        async def run(*_: object, **__: object) -> int:
            made.append(name)
            if name == fails:
                raise SQLAlchemyError("synthetic")
            return 0

        monkeypatch.setattr(activities, name, run)

    async def scenario(client: Client, acme: Tenant, _: Tenant) -> None:
        del client
        run = activities.MembersSyncActivities(acme.work, acme.directory)
        join(acme, "ana", "tenant-admin")
        assert await ActivityEnvironment().run(run._compare, acme.context) is activities.Outcome.CORRECTED
        assert made == ["look_again", "tidy_groups"]  # who has to go comes first

    standing_in("look_again")
    standing_in("tidy_groups")
    with_worker(tenants, scenario)
