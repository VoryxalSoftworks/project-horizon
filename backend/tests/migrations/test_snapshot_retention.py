"""Retention of demand snapshots (issue #218, 02-data-platform §6), on a migrated throwaway database and the local
stack: which versions go, which files go with them, files no snapshot lists, and who may remove what.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import io
import uuid
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from local_database import Connect
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_data_quality import staged
from test_demand_snapshots import committed, rows_of
from test_ingestion import ACTOR, new_tenant, runtime

from horizon.core.canonical.contracts import Grain
from horizon.core.db_roles import API, OWNER, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.ids import made_at, uuid7
from horizon.core.lake import TenantLake
from horizon.core.tenancy import TenantContext
from horizon.modules.audit import api as audit
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application import retention
from horizon.modules.ingestion.application.quality import validate_batch
from horizon.modules.ingestion.application.readiness import profile_snapshot
from horizon.modules.ingestion.application.snapshots import commit_batch
from horizon.modules.ingestion.infrastructure import snapshot_tables

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

# Three months of weekly history; each later batch corrects one week, so most files are shared between versions.
HISTORY = b"sku,week,qty\nA,2026-01-05,1\nA,2026-02-02,2\nA,2026-03-02,3\n"
WEEKS = ("2026-01-05", "2026-02-02", "2026-03-02")
GRAIN = '{"keys": ["item_code"], "bucket": "week"}'
BY_BRANCH = ingestion.ColumnMapping(
    dataset="demand_history",
    columns={"item_code": "sku", "location_code": "branch", "period_start": "week", "quantity": "qty"},
    constants={"observation_state": "observed"},
    grain=Grain(frozenset({"item_code", "location_code"}), "week"),
)


async def versions(context: TenantContext, count: int) -> list[ingestion.DemandSnapshot]:
    made = [await committed(context, HISTORY)]
    for n in range(1, count):
        made.append(await committed(context, f"sku,week,qty\nA,{WEEKS[n % 3]},{n + 10}\n".encode()))
    return made


async def referenced_by_a_run(context: TenantContext, snapshot_id: uuid.UUID) -> None:
    async with runtime(WORKER) as (work, _), work.transaction(context) as conn:
        await conn.execute(
            text(
                "INSERT INTO forecasting.runs (tenant_id, id, scope, snapshot_id, as_of, horizon, configuration, "
                "configuration_sha256, code_version) "
                "VALUES (:t, :id, 'default', :s, '2026-03-30', 4, '{}', :sha, 'test')"
            ),
            {"t": context.tenant_id, "id": uuid7(), "s": snapshot_id, "sha": "0" * 64},
        )


async def retain(context: TenantContext, batch_id: uuid.UUID, **kwargs: datetime) -> retention.Retained:
    async with runtime(WORKER) as (work, storage):
        return await retention.retain_snapshots(work, storage, context, batch_id, actor=ACTOR, **kwargs)


async def remaining(context: TenantContext) -> list[tuple[int, str]]:
    async with runtime(API) as (work, _), work.transaction(context) as conn:
        found = await conn.execute(
            text("SELECT version, grain->>'keys' FROM ingestion.demand_snapshots ORDER BY grain->>'keys', version")
        )
        return [(row[0], row[1]) for row in found]


async def exists(context: TenantContext, key: str) -> bool:
    async with runtime(WORKER) as (_, storage):
        return await storage.exists(key)


def test_old_versions_go_and_the_newest_26_and_referenced_ones_stay(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        made = await versions(acme, 30)
        await referenced_by_a_run(acme, made[1].id)  # version 2
        async with runtime(WORKER) as (work, storage):  # version 1 has its readiness numbers
            await profile_snapshot(work, storage, acme, made[0].batch_id)
        other = await staged(acme, b"sku,branch,week,qty\nA,01,2026-01-05,7\n", BY_BRANCH)
        async with runtime(WORKER) as (work, storage):
            await validate_batch(work, storage, acme, other.id, actor=ACTOR)
            await commit_batch(work, storage, acme, other.id, actor=ACTOR)
        newest_before = await rows_of(acme, made[-1])
        fifth_before = await rows_of(acme, made[4])
        gone = {f.file.key for s in (made[0], made[2], made[3]) for f in s.files}
        kept = {f.file.key for s in made[4:] for f in s.files} | {f.file.key for f in made[1].files}

        retained = await retain(acme, made[-1].batch_id)

        assert retained.snapshots == 3  # versions 1, 3 and 4
        versions_left = sorted(v for v, keys in await remaining(acme) if "location_code" not in keys)
        assert versions_left == [2, *range(5, 31)]
        assert [v for v, keys in await remaining(acme) if "location_code" in keys] == [1]  # another grain
        assert retained.files == len(gone - kept)
        for key in gone - kept:
            assert not await exists(acme, key)
        for key in kept:
            assert await exists(acme, key)
        assert await rows_of(acme, made[-1]) == newest_before  # read whole: every checksum matches
        assert await rows_of(acme, made[4]) == fifth_before
        async with runtime(API) as (work, _), work.transaction(acme) as conn:
            readiness = await conn.execute(text("SELECT count(*) FROM ingestion.dq_readiness"))
            assert readiness.scalar() == 0
        async with runtime(API) as (work, _):
            events, _ = await audit.list_events(
                work, acme, audit.EventFilter(action="demand_snapshot.removed"), PageParams(limit=100, cursor=None)
            )
        assert sorted(e.target_id for e in events) == sorted(str(made[i].id) for i in (0, 2, 3))
        assert all(set(e.details) == {"version", "files"} for e in events)

        again = await retain(acme, made[-1].batch_id)  # a retry removes nothing more
        assert again.snapshots == 0
        later = datetime.now(UTC) + timedelta(days=2)  # the removed versions' prefixes are old now
        swept = await retain(acme, made[-1].batch_id, now=later)
        assert swept.orphans == 0  # what they share with kept versions stays
        assert await rows_of(acme, made[4]) == fifth_before

    asyncio.run(scenario())


def test_retention_waits_for_a_commit_of_the_same_grain(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await committed(acme, HISTORY)
        async with runtime(WORKER) as (work, _):
            async with work.transaction(acme) as conn:  # a commit of the grain holds its lock
                await snapshot_tables.lock_grain(conn, snapshot_tables.DEMAND, acme.tenant_id, first.grain)
                waiting = asyncio.create_task(retain(acme, first.batch_id))
                await asyncio.sleep(0.5)
                assert not waiting.done()
            assert (await waiting).snapshots == 0

    asyncio.run(scenario())


def test_files_no_snapshot_lists_go_once_no_commit_can_use_them(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await committed(acme, HISTORY)
        now = datetime.now(UTC)
        old = _uuid7_at(now - timedelta(hours=25))
        young = _uuid7_at(now - timedelta(hours=1))
        async with runtime(WORKER) as (work, storage):
            lake = TenantLake(storage, acme)
            keys = {}
            for attempt in (old, young):
                prefix = lake.layout.curated("demand_history", attempt)
                keys[attempt] = await lake.write_file(
                    prefix, "part-0.parquet", io.BytesIO(b"x"), "application/octet-stream"
                )

        retained = await retain(acme, first.batch_id, now=now)

        assert retained.orphans == 1
        assert not await exists(acme, keys[old])
        assert await exists(acme, keys[young])  # a commit attempt could still record it
        assert all([await exists(acme, f.file.key) for f in first.files])
        later = await retain(acme, first.batch_id, now=now + timedelta(hours=2))
        assert later.orphans == 0  # one sweep a day per tenant

    asyncio.run(scenario())


def test_the_runtimes_cannot_remove_snapshots_and_only_the_worker_applies_the_rule(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await committed(acme, HISTORY)
        for role in (API, WORKER):
            for statement in (
                "DELETE FROM ingestion.demand_snapshots",
                "DELETE FROM ingestion.demand_snapshot_files",
                "UPDATE ingestion.demand_snapshots SET rows = 0",
            ):
                with pytest.raises(DBAPIError, match="permission denied"):
                    async with runtime(role) as (work, _), work.transaction(acme) as conn:
                        await conn.execute(text(statement))
        call = "SELECT * FROM ingestion.remove_demand_snapshots(CAST(:g AS jsonb), :keep, 10)"
        grain = '{"keys": ["item_code"], "bucket": "week"}'
        with pytest.raises(DBAPIError, match="permission denied"):
            async with runtime(API) as (work, _), work.transaction(acme) as conn:
                await conn.execute(text(call), {"g": grain, "keep": 26})
        with pytest.raises(DBAPIError, match="keep must be at least 26"):
            async with runtime(WORKER) as (work, _), work.transaction(acme) as conn:
                await conn.execute(text(call), {"g": grain, "keep": 1})
        assert await remaining(acme) == [(first.version, '["item_code"]')]

    asyncio.run(scenario())


def test_without_a_tenant_the_rule_refuses_to_run(
    migrated: str, tenants: list[TenantContext], connect: Connect
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await versions(acme, 1)
        worker = await connect(WORKER, migrated)
        try:
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="no tenant is bound"):
                await worker.fetch("SELECT * FROM ingestion.remove_demand_snapshots($1::jsonb, 26, 10)", GRAIN)
        finally:
            await worker.close()
        assert len(await remaining(acme)) == 1

    asyncio.run(scenario())


def test_a_backlog_goes_a_bounded_number_of_versions_at_a_time(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await versions(acme, 29)  # versions 1 to 3 are beyond the newest 26
        removed = []
        for _ in range(4):
            async with runtime(WORKER) as (work, _), work.transaction(acme) as conn:
                found = await conn.execute(
                    text("SELECT version FROM ingestion.remove_demand_snapshots(CAST(:g AS jsonb), 26, 2)"),
                    {"g": GRAIN},
                )
                removed.append([row[0] for row in found])
        assert removed == [[1, 2], [3], [], []]

    asyncio.run(scenario())


def test_a_run_holds_its_snapshot(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        with pytest.raises(DBAPIError, match="runs_snapshot_fkey"):  # no run on a snapshot that is gone
            await referenced_by_a_run(acme, uuid7())
        made = await versions(acme, 27)
        async with runtime(WORKER) as (work, _):
            async with work.transaction(acme) as conn:
                await conn.execute(
                    text("SELECT * FROM ingestion.remove_demand_snapshots(CAST(:g AS jsonb), 26, 1)"), {"g": GRAIN}
                )
                # A run registered on version 1 before this removal commits waits for it, then fails.
                racing = asyncio.create_task(referenced_by_a_run(acme, made[0].id))
                await asyncio.sleep(0.5)
                assert not racing.done()
            with pytest.raises(DBAPIError, match="runs_snapshot_fkey"):
                await racing
        assert [v for v, _ in await remaining(acme)][0] == 2

    asyncio.run(scenario())


def test_the_sweep_deletes_files_a_failed_retention_left_and_keeps_listed_ones(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        made = await versions(acme, 27)
        async with runtime(WORKER) as (work, _), work.transaction(acme) as conn:  # rows go, files stay: a crash
            found = await conn.execute(
                text("SELECT object_keys FROM ingestion.remove_demand_snapshots(CAST(:g AS jsonb), 26, 1)"),
                {"g": GRAIN},
            )
            left = [key for row in found for key in row[0]]
        shared = {f.file.key for f in made[0].files} - set(left)  # files of version 1 that newer versions list
        assert left and shared

        swept = await retain(acme, made[-1].batch_id, now=datetime.now(UTC) + timedelta(days=2))

        assert swept.orphans == len(left)
        for key in left:
            assert not await exists(acme, key)
        for key in shared:  # listed by a kept snapshot, under the removed version's prefix
            assert await exists(acme, key)
        assert await rows_of(acme, made[-1])

    asyncio.run(scenario())


def test_a_sweep_over_its_limit_carries_on_at_the_next_commit(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retention, "MAX_SWEPT", 1)

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await committed(acme, HISTORY)
        now = datetime.now(UTC)
        keys = []
        async with runtime(WORKER) as (_, storage):
            lake = TenantLake(storage, acme)
            for hours in (25, 26):
                prefix = lake.layout.curated("demand_history", _uuid7_at(now - timedelta(hours=hours)))
                body = io.BytesIO(b"x")
                keys.append(await lake.write_file(prefix, "part-0.parquet", body, "application/octet-stream"))

        assert (await retain(acme, first.batch_id, now=now)).orphans == 1
        assert (await retain(acme, first.batch_id, now=now + timedelta(minutes=1))).orphans == 1
        assert (await retain(acme, first.batch_id, now=now + timedelta(minutes=2))).orphans == 0
        assert not [key for key in keys if await exists(acme, key)]

    asyncio.run(scenario())


def test_a_sweep_that_fails_is_taken_again_after_its_lease(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        now = datetime.now(UTC)
        async with runtime(WORKER) as (work, _):
            async with work.transaction(acme) as conn:
                assert await snapshot_tables.claim_sweep(
                    conn, acme.tenant_id, now, timedelta(days=1), timedelta(minutes=30)
                )
            async with work.transaction(acme) as conn:  # the claimant failed and recorded nothing
                assert not await snapshot_tables.claim_sweep(
                    conn, acme.tenant_id, now + timedelta(minutes=10), timedelta(days=1), timedelta(minutes=30)
                )
            async with work.transaction(acme) as conn:
                assert await snapshot_tables.claim_sweep(
                    conn, acme.tenant_id, now + timedelta(minutes=31), timedelta(days=1), timedelta(minutes=30)
                )

    asyncio.run(scenario())


@pytest.mark.whole
def test_a_new_reference_to_a_snapshot_must_be_known_to_the_retention(migrated: str, connect: Connect) -> None:
    """`remove_demand_snapshots` keeps snapshots that `forecasting.runs` references and removes the rows of
    `dq_readiness` and `demand_snapshot_files` with them. `remove_inventory_snapshots` keeps those that a run
    references too, and removes `inventory_snapshot_files`. A table that starts to reference either (a published
    plan, say) must be added to that function, then here. An id kept only inside a JSON
    column is not seen here: store it in a column with a foreign key."""

    async def scenario() -> None:
        owner = await connect(OWNER, migrated)
        try:
            columns = await owner.fetch(
                "SELECT table_schema || '.' || table_name || '.' || column_name AS c FROM information_schema.columns "
                "WHERE column_name LIKE '%snapshot_id%' "
                "AND table_schema NOT IN ('pg_catalog', 'information_schema', 'support')"  # support: views only
            )
            references = await owner.fetch(
                "SELECT conrelid::regclass::text AS t FROM pg_constraint "
                "WHERE contype = 'f' AND confrelid = 'ingestion.demand_snapshots'::regclass"
            )
            to_inventory = await owner.fetch(
                "SELECT conrelid::regclass::text AS t FROM pg_constraint "
                "WHERE contype = 'f' AND confrelid = 'ingestion.inventory_snapshots'::regclass"
            )
        finally:
            await owner.close()
        assert {row["c"] for row in columns} == {
            "forecasting.runs.inventory_snapshot_id",
            "forecasting.runs.snapshot_id",
            "ingestion.demand_snapshot_files.snapshot_id",
            "ingestion.dq_readiness.snapshot_id",
            "ingestion.inventory_snapshot_files.snapshot_id",  # inventory: its own snapshots
            # Says which balances were used, and holds nothing: the suggestions have the numbers they came from.
            "inventory.replenishment_calculations.balance_snapshot_id",
            "inventory.replenishment_automation.balance_snapshot_id",  # to tell newer balances from older ones only
        }
        assert {row["t"] for row in references} == {
            "forecasting.runs",  # kept while referenced
            "ingestion.demand_snapshot_files",
            "ingestion.dq_readiness",
        }
        assert {row["t"] for row in to_inventory} == {"forecasting.runs", "ingestion.inventory_snapshot_files"}

    asyncio.run(scenario())


def test_a_uuid7_tells_when_its_attempt_began() -> None:
    moment = datetime(2026, 12, 16, 12, tzinfo=UTC)
    assert made_at(_uuid7_at(moment)) == moment


def _uuid7_at(moment: datetime) -> uuid.UUID:
    millis = int(moment.timestamp() * 1000)
    return uuid.UUID(int=(millis << 80) | (uuid7().int & ((1 << 80) - 1)))
