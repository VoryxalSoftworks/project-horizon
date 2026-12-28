"""A published plan version freezes by itself as its first period begins (issue #32, 05-planning-engine §2), on a
throwaway database. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, time, timedelta

import asyncpg
import pytest
from local_database import connect_as
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_forecast_runs import ACTOR, AS_OF
from test_ingestion import grants
from test_plan_versions import Plans, with_plans

from horizon.core.db_roles import ADMIN, WORKER
from horizon.core.schedules import run_due
from horizon.core.settings import load_settings
from horizon.core.temporal import connect
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import workflow_id
from horizon.entrypoints.scheduler import starters
from horizon.modules.planning import api as planning
from horizon.modules.planning.application.versions import freeze_due_version

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

AHEAD = ((datetime.now(UTC).date() - AS_OF).days // 7 + 5) * 7  # a run whose first week begins in a month


async def freeze(p: Plans, path: str) -> bool:
    return await freeze_due_version(p.work, p.acme, uuid.UUID(path.rsplit("/", 1)[1]), actor=ACTOR)


async def due(p: Plans, kind: str) -> dict[str, datetime]:
    async with p.api.app.state.unit_of_work.engine.connect() as connection:
        query = text("SELECT item_id, due_at FROM core.due_work WHERE tenant_id = :t AND kind = :kind")
        rows = await connection.execute(query, {"t": p.acme.tenant_id, "kind": kind})
        return {row.item_id: row.due_at for row in rows}


def begins(days: int) -> datetime:
    return datetime.combine(AS_OF + timedelta(days=days), time(3), tzinfo=UTC)


def test_a_published_version_freezes_when_its_first_period_begins(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(p: Plans) -> None:
        path = await p.made(await p.run(days=AHEAD + 2), "published")  # as of a Wednesday: its week began on Monday
        version = path.rsplit("/", 1)[1]
        assert set(await due(p, planning.ACCURACY_KIND)) == {"all"}
        found = (await p.ask("GET", path)).json()
        assert datetime.fromisoformat(found["freezes_at"]) == begins(AHEAD)
        assert await due(p, planning.FREEZE_KIND) == {version: begins(AHEAD)}
        assert not await freeze(p, path) and await p.status(path) == "published"

        admin = await connect_as(ADMIN, migrated)
        await admin.execute("SET session_replication_role = replica")  # its time comes
        await admin.execute("UPDATE planning.plan_versions SET freezes_at = now() WHERE id = $1", uuid.UUID(version))
        await admin.close()
        assert await freeze(p, path)
        frozen = (await p.ask("GET", path)).json()
        assert (frozen["status"], frozen["frozen_by"]) == ("frozen", ACTOR.id) and frozen["frozen_at"] is not None

    with_plans(tenants, scenario)


def test_a_version_published_after_that_freezes_at_once(migrated: str, tenants: list[TenantContext]) -> None:
    """Through the scheduler, whose next tick starts it."""

    async def scenario(p: Plans) -> None:
        path = await p.made(await p.run(), "published")
        version = path.rsplit("/", 1)[1]
        client = await connect(load_settings())
        api: UnitOfWork = p.api.app.state.unit_of_work
        only = {planning.FREEZE_KIND: starters(api, client, grants())[planning.FREEZE_KIND]}
        tick = await run_due(api.engine, only)
        assert (tick.started, tick.failed) == (1, 0)
        key = f"{version}.{int(begins(0).timestamp())}"
        handle = client.get_workflow_handle(workflow_id(str(p.acme.tenant_id), planning.FREEZE_KIND, key))
        assert (await handle.describe()).workflow_type == planning.FREEZE_KIND
        await handle.terminate()  # no worker of this test takes it: what it runs is called here
        later = await due(p, planning.FREEZE_KIND)
        assert later[version] > datetime.now(UTC) + timedelta(minutes=50)  # it looks again, should this one be lost
        assert await freeze(p, path) and await p.status(path) == "frozen"
        tick = await run_due(api.engine, only, now=later[version] + timedelta(minutes=1))
        assert (tick.started, tick.failed) == (1, 0) and await due(p, planning.FREEZE_KIND) == {}

    with_plans(tenants, scenario)


def test_a_superseded_version_is_not_frozen(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(p: Plans) -> None:
        path = await p.made(await p.run(), "superseded")
        assert not await freeze(p, path) and await p.status(path) == "superseded"

    with_plans(tenants, scenario)


def test_a_newer_version_leaves_a_frozen_one_as_it_is(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(p: Plans) -> None:
        run = await p.run()
        path = await p.made(run, "published")
        assert await freeze(p, path)
        before = (await p.ask("GET", path)).json()
        newer = await p.made(run, "published")
        assert (await p.ask("GET", path)).json() == before
        assert await p.status(newer) == "published"

    with_plans(tenants, scenario)


def test_freezing_twice_changes_nothing(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(p: Plans) -> None:
        path = await p.made(await p.run(), "published")
        assert await freeze(p, path)
        before = (await p.ask("GET", path)).json()
        assert not await freeze(p, path)
        assert (await p.ask("GET", path)).json() == before
        listed = await p.ask("GET", f"/v1/audit-events?actor_id={ACTOR.id}&limit=1000", "tenant-admin")
        frozen = [one for one in listed.json()["items"] if one["action"] == "plan_version.frozen"]
        assert [one["target_id"] for one in frozen] == [path.rsplit("/", 1)[1]]

    with_plans(tenants, scenario)


def test_the_worker_cannot_freeze_before_the_time(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(p: Plans) -> None:
        path = await p.made(await p.run(days=AHEAD), "published")
        version = path.rsplit("/", 1)[1]
        for statement in ("freezes_at = now()", "status = 'frozen'"):
            with pytest.raises(DBAPIError, match="permission denied"):
                async with p.work.transaction(p.acme) as connection:
                    await connection.execute(
                        text(f"UPDATE planning.plan_versions SET {statement} WHERE id = :id"),  # noqa: S608
                        {"id": version},
                    )
        worker = await connect_as(WORKER, migrated)
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="no tenant is bound"):
            await worker.execute("SELECT planning.freeze_due_plan($1, 'x')", uuid.UUID(version))
        await worker.close()
        admin = await connect_as(ADMIN, migrated)
        with pytest.raises(asyncpg.CheckViolationError, match="nobody chooses"):
            await admin.execute(
                "UPDATE planning.plan_versions SET status = 'superseded', superseded_at = now(), freezes_at = now(), "
                "revision = revision + 1 WHERE id = $1",
                uuid.UUID(version),
            )
        await admin.close()
        assert not await freeze(p, path) and await p.status(path) == "published"

    with_plans(tenants, scenario)
