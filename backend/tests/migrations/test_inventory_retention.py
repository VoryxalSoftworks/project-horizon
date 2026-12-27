"""Retention of inventory snapshots (issue #301, 02-data-platform §2.5, §6), on a migrated throwaway database and
the local stack. It follows the rules of demand snapshots (test_snapshot_retention.py), with its own database
function; the daily sweep is one for both datasets.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import io
import uuid
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest
from alembic import command
from local_database import Connect
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_data_quality import staged
from test_demand_snapshots import committed as committed_demand
from test_ingestion import ACTOR, new_tenant, runtime
from test_inventory_snapshots import balances, body, committed
from test_migrations import alembic_config
from test_snapshot_retention import _uuid7_at, exists

from horizon.core.canonical.contracts import Grain
from horizon.core.db_roles import API, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.lake import TenantLake
from horizon.core.tenancy import TenantContext
from horizon.modules.audit import api as audit
from horizon.modules.forecasting.infrastructure import runs_table
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application import retention
from horizon.modules.ingestion.application.quality import validate_batch
from horizon.modules.ingestion.application.snapshots import commit_batch
from horizon.modules.ingestion.infrastructure import snapshot_tables

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

# Three months of weekly balances; each later batch sends one week again, so most files are shared by versions.
WEEKS = ("2026-01-05", "2026-02-02", "2026-03-02")
HISTORY = body(("A", WEEKS[0], 1), ("A", WEEKS[1], 2), ("A", WEEKS[2], 3))
GRAIN = '{"keys": ["item_code", "location_code"], "bucket": "week"}'
REMOVE = "SELECT * FROM ingestion.remove_inventory_snapshots(CAST(:g AS jsonb), :keep, :most)"
DAILY = ingestion.ColumnMapping(
    dataset="inventory_snapshot",
    columns={"item_code": "sku", "location_code": "branch", "snapshot_date": "week", "on_hand": "qty"},
    grain=Grain(frozenset({"item_code", "location_code"}), "day"),
)


async def versions(context: TenantContext, count: int) -> list[ingestion.InventorySnapshot]:
    made = [await committed(context, HISTORY)]
    for n in range(1, count):
        made.append(await committed(context, body(("A", WEEKS[n % 3], n + 10))))
    return made


async def retain(context: TenantContext, batch_id: uuid.UUID, now: datetime | None = None) -> retention.Retained:
    async with runtime(WORKER) as (work, storage):
        return await retention.retain_snapshots(work, storage, context, batch_id, actor=ACTOR, now=now)


async def remaining(context: TenantContext) -> dict[str, list[int]]:
    """The versions left, by the bucket of their grain."""
    found: dict[str, list[int]] = {}
    async with runtime(API) as (work, _), work.transaction(context) as conn:
        query = "SELECT grain->>'bucket', version FROM ingestion.inventory_snapshots ORDER BY version"
        for bucket, version in await conn.execute(text(query)):
            found.setdefault(bucket, []).append(version)
    return found


async def unlisted_file(context: TenantContext, dataset: str, attempt: uuid.UUID) -> str:
    """A file of a commit attempt that made no snapshot."""
    async with runtime(WORKER) as (_, storage):
        lake = TenantLake(storage, context)
        prefix = lake.layout.curated(dataset, attempt)
        return await lake.write_file(prefix, "part-0.parquet", io.BytesIO(b"x"), "application/octet-stream")


def test_old_inventory_versions_go_and_the_newest_26_stay(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        made = await versions(acme, 29)
        await committed(globex, HISTORY)
        daily = await staged(acme, HISTORY, DAILY)
        async with runtime(WORKER) as (work, storage):
            await validate_batch(work, storage, acme, daily.id, actor=ACTOR)
            await commit_batch(work, storage, acme, daily.id, actor=ACTOR)

        retained = await retain(acme, made[-1].batch_id)

        assert retained.snapshots == 3
        assert await remaining(acme) == {"week": list(range(4, 30)), "day": [1]}  # the other grain is untouched
        assert await remaining(globex) == {"week": [1]}
        assert (await retain(acme, made[-1].batch_id)).snapshots == 0  # a retry removes nothing more

    asyncio.run(scenario())


async def referenced_by_a_run(context: TenantContext, inventory_id: uuid.UUID) -> None:
    demand = await committed_demand(context, b"sku,week,qty\nA,2026-01-05,1\n")
    values: dict[str, object] = {
        "scope": "default",
        "snapshot_id": demand.id,
        "inventory_snapshot_id": inventory_id,
        "as_of": date(2026, 1, 12),
        "horizon": 1,
        "configuration": {},
        "configuration_sha256": "0" * 64,
        "code_version": "test",
    }
    async with runtime(WORKER) as (work, _), work.transaction(context) as conn:
        await runs_table.insert_run(conn, context.tenant_id, uuid.uuid4(), values)


def test_an_inventory_snapshot_that_a_run_references_stays(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        made = await versions(acme, 29)
        await referenced_by_a_run(acme, made[1].id)
        await retain(acme, made[-1].batch_id)
        assert (await remaining(acme))["week"] == [2, *range(4, 30)]
        assert await balances(acme, made[1])  # its files are there

    asyncio.run(scenario())


def test_a_downgrade_stops_while_a_run_has_an_inventory_snapshot(migrated: str, tenants: list[TenantContext]) -> None:
    async def made(name: str) -> tuple[TenantContext, uuid.UUID]:
        tenant = await new_tenant(tenants, name)
        return tenant, (await committed(tenant, HISTORY)).id

    acme, inventory_id = asyncio.run(made("acme"))  # an inventory snapshot alone does not stop it
    command.downgrade(alembic_config(), "4b8e1d6f2a97")
    command.upgrade(alembic_config(), "head")
    asyncio.run(referenced_by_a_run(acme, inventory_id))
    with pytest.raises(DBAPIError, match="runs_downgrade_check"):
        command.downgrade(alembic_config(), "4b8e1d6f2a97")


def test_a_newer_inventory_snapshot_reads_whole_after_one_it_shares_files_with_goes(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        made = await versions(acme, 27)
        oldest, second = made[0], made[1]  # version 2 rewrote February and lists version 1's January and March
        first_files, kept = ({f.file.key for f in s.files} for s in (oldest, second))
        shared, alone = first_files & kept, first_files - kept
        assert len(shared) == 2 and len(alone) == 1

        retained = await retain(acme, made[-1].batch_id)

        assert (retained.snapshots, retained.files) == (1, 1)
        assert not any([await exists(acme, key) for key in alone])
        assert all([await exists(acme, key) for key in shared])
        # Every file is checked against its SHA-256 as it is read.
        whole = {
            ("A", "01", date(2026, 1, 5)): 1,
            ("A", "01", date(2026, 2, 2)): 11,
            ("A", "01", date(2026, 3, 2)): 3,
        }
        assert await balances(acme, second) == whole
        swept = await retain(acme, made[-1].batch_id, datetime.now(UTC) + timedelta(days=2))
        assert swept.orphans == 0  # listed files under the removed version's prefix stay
        assert await balances(acme, second) == whole

    asyncio.run(scenario())


def test_each_inventory_removal_is_audited(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        made = await versions(acme, 28)
        await retain(acme, made[-1].batch_id)
        async with runtime(API) as (work, _):
            events, _ = await audit.list_events(
                work, acme, audit.EventFilter(action="inventory_snapshot.removed"), PageParams(limit=100, cursor=None)
            )
        assert sorted(str(e.target_id) for e in events) == sorted(str(s.id) for s in made[:2])
        assert {e.details["version"] for e in events} == {1, 2}
        assert all(set(e.details) == {"version", "files"} for e in events)

    asyncio.run(scenario())


def test_inventory_retention_waits_for_a_commit_of_the_same_grain(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        made = await versions(acme, 27)
        async with runtime(WORKER) as (work, _):
            async with work.transaction(acme) as conn:  # a commit of the grain holds its lock
                await snapshot_tables.lock_grain(conn, snapshot_tables.INVENTORY, acme.tenant_id, made[0].grain)
                waiting = asyncio.create_task(retain(acme, made[-1].batch_id))
                await asyncio.sleep(0.5)
                assert not waiting.done()
            assert (await waiting).snapshots == 1

    asyncio.run(scenario())


def test_unlisted_inventory_files_go_after_24_hours(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await committed(acme, HISTORY)
        now = datetime.now(UTC)
        old = await unlisted_file(acme, "inventory_snapshot", _uuid7_at(now - timedelta(hours=25)))
        young = await unlisted_file(acme, "inventory_snapshot", _uuid7_at(now - timedelta(hours=1)))

        assert (await retain(acme, first.batch_id, now)).orphans == 1

        assert not await exists(acme, old)
        assert await exists(acme, young)  # a commit attempt could still record it
        assert all([await exists(acme, f.file.key) for f in first.files])

    asyncio.run(scenario())


def test_one_sweep_covers_both_datasets(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retention, "MAX_SWEPT", 1)  # per dataset: a backlog of one never holds back the other

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await committed(acme, HISTORY)
        now = datetime.now(UTC)
        for hours in (25, 26):
            await unlisted_file(acme, "demand_history", _uuid7_at(now - timedelta(hours=hours)))
        stock = await unlisted_file(acme, "inventory_snapshot", _uuid7_at(now - timedelta(hours=25)))

        assert (await retain(acme, first.batch_id, now)).orphans == 2
        assert not await exists(acme, stock)
        # The demand file over the limit goes at the next commit, instead of a day later.
        assert (await retain(acme, first.batch_id, now + timedelta(minutes=1))).orphans == 1
        assert (await retain(acme, first.batch_id, now + timedelta(minutes=2))).orphans == 0

    asyncio.run(scenario())


def test_only_the_worker_applies_the_inventory_rule(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        await versions(acme, 27)
        for role in (API, WORKER):
            for statement in (
                "DELETE FROM ingestion.inventory_snapshots",
                "DELETE FROM ingestion.inventory_snapshot_files",
                "UPDATE ingestion.inventory_snapshots SET rows = 0",
            ):
                with pytest.raises(DBAPIError, match="permission denied"):
                    async with runtime(role) as (work, _), work.transaction(acme) as conn:
                        await conn.execute(text(statement))
        for role, keep, most, refusal in (
            (API, 26, 10, "permission denied"),
            (WORKER, 25, 10, "keep must be at least 26"),
            (WORKER, 26, 101, "max_removed must be between 1 and 100"),
        ):
            with pytest.raises(DBAPIError, match=refusal):
                async with runtime(role) as (work, _), work.transaction(acme) as conn:
                    await conn.execute(text(REMOVE), {"g": GRAIN, "keep": keep, "most": most})
        async with runtime(WORKER) as (work, _), work.transaction(globex) as conn:  # another tenant's are not seen
            assert (await conn.execute(text(REMOVE), {"g": GRAIN, "keep": 26, "most": 10})).all() == []
        assert await remaining(acme) == {"week": list(range(1, 28))}

    asyncio.run(scenario())


def test_without_a_tenant_the_inventory_rule_refuses_to_run(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        worker = await connect(WORKER, migrated)
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="no tenant is bound"):
                await worker.fetch("SELECT * FROM ingestion.remove_inventory_snapshots($1::jsonb, 26, 10)", GRAIN)
        finally:
            await worker.close()

    asyncio.run(scenario())
