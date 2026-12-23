"""Demand snapshots end to end (issue #149), on a migrated throwaway database and the local stack: from an upload
over HTTP to the snapshot's rows, corrections, batches that commit at once, retries, and what nobody may change.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import io
import uuid
from collections.abc import Awaitable, Callable
from datetime import date
from pathlib import Path
from typing import Any

import asyncpg
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_data_quality import CANONICAL, SMALL, staged
from test_ingestion import ACTOR, new_tenant, runtime
from test_migrations import alembic_config
from test_upload_routes import VIEWER, Api, ingested, uploaded, with_api

from horizon.core.canonical.contracts import Grain
from horizon.core.db_roles import ADMIN, API, WORKER
from horizon.core.http.pagination import PageParams
from horizon.core.lake import InvalidLakePath
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.modules.audit import api as audit
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application import snapshots
from horizon.modules.ingestion.application.quality import validate_batch
from horizon.modules.ingestion.application.snapshots import commit_batch
from horizon.synthetic import resolve, write_dataset

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
TABLES = ("ingestion.demand_snapshots", "ingestion.demand_snapshot_files")


async def validated(context: TenantContext, body: bytes, mapping: ingestion.ColumnMapping = SMALL) -> ingestion.Batch:
    """A batch that passed its checks and that no workflow commits."""
    batch = await staged(context, body, mapping)
    async with runtime(WORKER) as (work, storage):
        batch = await validate_batch(work, storage, context, batch.id, actor=ACTOR)
    assert batch.status is ingestion.BatchStatus.VALIDATED
    return batch


async def committed(
    context: TenantContext, body: bytes, mapping: ingestion.ColumnMapping = SMALL
) -> ingestion.DemandSnapshot:
    batch = await validated(context, body, mapping)
    async with runtime(WORKER) as (work, storage):
        batch = await commit_batch(work, storage, context, batch.id, actor=ACTOR)
        assert batch.status is ingestion.BatchStatus.COMMITTED and batch.snapshot_id is not None
        return await ingestion.get_snapshot(work, context, batch.snapshot_id)


async def rows_of(context: TenantContext, snapshot: ingestion.DemandSnapshot) -> dict[tuple[str, date], float]:
    async with runtime(WORKER) as (_, storage):
        tables = [table async for table in ingestion.read_snapshot(storage, context, snapshot)]
    rows = pa.concat_tables(tables).to_pylist()
    found = {(row["item_code"], row["period_start"]): row["quantity"] for row in rows}
    assert len(found) == len(rows) == snapshot.rows
    return found


def test_an_accepted_upload_becomes_a_snapshot_with_its_rows(
    migrated: str, tenants: list[TenantContext], tmp_path: Path
) -> None:
    write_dataset(resolve("tiny"), tmp_path)
    body = (tmp_path / "canonical/demand_history.csv").read_bytes()
    source = pq.read_table(tmp_path / "canonical/demand_history.parquet")

    async def scenario(api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        upload = await uploaded(api, acme, body)
        batch = await ingested(api, acme, upload["id"], CANONICAL)
        assert batch["status"] == "committed"
        report = await api.http.get(f"/v1/batches/{batch['id']}/dq-report", headers=api.caller(acme, VIEWER))
        assert report.status_code == 200 and report.json()["rows"] == source.num_rows

        async with runtime(WORKER) as (work, storage):
            snapshot = await ingestion.get_snapshot(work, acme, uuid.UUID(batch["snapshot_id"]))
            table = pa.concat_tables([part async for part in ingestion.read_snapshot(storage, acme, snapshot)])
            with pytest.raises(ingestion.SnapshotNotFound):
                await ingestion.get_snapshot(work, globex, snapshot.id)
            with pytest.raises(InvalidLakePath):
                [part async for part in ingestion.read_snapshot(storage, globex, snapshot)]
        async with runtime(API) as (work, _):
            events, _ = await audit.list_events(
                work, acme, audit.EventFilter(action="snapshot.created"), PageParams(10, None)
            )

        assert snapshot.grain == CANONICAL.grain and snapshot.version == 1 and snapshot.base_id is None
        assert str(snapshot.batch_id) == batch["id"] and snapshot.source_batches == (snapshot.batch_id,)
        assert snapshot.rows == source.num_rows == table.num_rows == sum(f.file.rows for f in snapshot.files)
        names = ["period_start", "item_code", "location_code", "customer_code", "channel_code", "demand_type"]
        order = [(name, "ascending") for name in names]
        columns = [*names, "quantity", "value", "observation_state"]
        assert table.sort_by(order).select(columns).to_pylist() == source.sort_by(order).select(columns).to_pylist()
        assert [(event.target_id, event.details["rows"]) for event in events] == [(str(snapshot.id), source.num_rows)]

    with_api(scenario)


def test_a_correction_makes_a_new_snapshot_and_leaves_the_old_one(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        history = b"sku,week,qty\nA,2026-01-05,1\nA,2026-02-02,2\nB,2026-02-02,3\nA,2026-02-09,4\nA,2026-03-02,5\n"
        first = await committed(acme, history)
        before = await rows_of(acme, first)

        second = await committed(acme, b"sku,week,qty\nA,2026-02-02,20\n")

        assert (second.version, second.base_id, second.grain) == (2, first.id, first.grain)
        assert second.window == ingestion.Window(date(2026, 2, 2), date(2026, 2, 2))
        assert await rows_of(acme, second) == {
            ("A", date(2026, 1, 5)): 1,
            ("A", date(2026, 2, 2)): 20,  # corrected; B has no row in the new window, so it is gone
            ("A", date(2026, 2, 9)): 4,
            ("A", date(2026, 3, 2)): 5,
        }
        assert second.rows_replaced == 2
        assert second.source_batches == (first.batch_id, second.batch_id)
        shared = {f.file for f in first.files} & {f.file for f in second.files}
        assert {f.month for f in second.files if f.file in shared} == {date(2026, 1, 1), date(2026, 3, 1)}
        async with runtime(API) as (work, _):
            assert await ingestion.get_snapshot(work, acme, first.id) == first
        assert await rows_of(acme, first) == before

    asyncio.run(scenario())


def test_batches_that_commit_at_once_lose_no_rows(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        days = ("2026-01-05", "2026-01-12", "2026-01-19", "2026-02-02")
        batches = [await validated(acme, f"sku,week,qty\nA,{day},{n}\n".encode()) for n, day in enumerate(days)]
        async with runtime(WORKER) as (work, storage):
            # Each twice: a slow attempt and the retry that Temporal starts after it.
            done = await asyncio.gather(
                *(commit_batch(work, storage, acme, batch.id, actor=ACTOR) for batch in batches * 2)
            )
            found = [await ingestion.get_snapshot(work, acme, i) for i in {b.snapshot_id for b in done} if i]
        found.sort(key=lambda snapshot: snapshot.version)

        assert [snapshot.version for snapshot in found] == [1, 2, 3, 4]
        assert [s.base_id for s in found] == [None, *(s.id for s in found[:-1])]
        expected = {("A", date.fromisoformat(day)): float(n) for n, day in enumerate(days)}
        assert await rows_of(acme, found[-1]) == expected

    asyncio.run(scenario())


def test_batches_of_different_months_that_commit_at_once_are_merged_once_each(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A load of many months in separate files: losing the race costs a transaction, not the merge again."""
    merges: list[uuid.UUID] = []
    merge = snapshots.merge

    async def counted(lake: Any, prefix: Any, batch_id: uuid.UUID, *args: Any) -> Any:  # noqa: ANN401
        merges.append(batch_id)
        return await merge(lake, prefix, batch_id, *args)

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        weeks = [f"2025-{month:02d}-{day}" for month, day in ((1, "06"), (2, "03"), (3, "03"), (4, "07"), (5, "05"))]
        batches = [await validated(acme, f"sku,week,qty\nA,{week},1\n".encode()) for week in weeks]
        monkeypatch.setattr(snapshots, "merge", counted)
        async with runtime(WORKER) as (work, storage):
            done = await asyncio.gather(*(commit_batch(work, storage, acme, b.id, actor=ACTOR) for b in batches))
            found = [await ingestion.get_snapshot(work, acme, b.snapshot_id) for b in done if b.snapshot_id]
        assert sorted(merges) == sorted(batch.id for batch in batches)
        assert max(snapshot.rows for snapshot in found) == 5

    asyncio.run(scenario())


def test_each_grain_has_its_own_line_of_snapshots(migrated: str, tenants: list[TenantContext]) -> None:
    by_branch = ingestion.ColumnMapping(
        dataset="demand_history",
        columns={"item_code": "sku", "location_code": "branch", "period_start": "week", "quantity": "qty"},
        constants={"observation_state": "observed"},
        grain=Grain(frozenset({"item_code", "location_code"}), "week"),
    )

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await committed(acme, b"sku,week,qty\nA,2026-01-05,1\n")
        batch = await staged(acme, b"sku,branch,week,qty\nA,01,2026-01-05,7\n", by_branch)
        async with runtime(WORKER) as (work, storage):
            await validate_batch(work, storage, acme, batch.id, actor=ACTOR)
            batch = await commit_batch(work, storage, acme, batch.id, actor=ACTOR)
            assert batch.snapshot_id is not None
            other = await ingestion.get_snapshot(work, acme, batch.snapshot_id)
        assert (first.version, other.version, other.base_id, other.rows_replaced) == (1, 1, None, 0)

    asyncio.run(scenario())


def test_a_commit_that_fails_leaves_nothing_and_its_retry_commits_once(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object, **__: object) -> None:
        raise ConnectionError

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        batch = await validated(acme, b"sku,week,qty\nA,2026-01-05,1\n")
        async with runtime(WORKER) as (work, storage):
            for step in ("snapshot_tables.insert_snapshot", "tables.mark_committed", "record"):
                with monkeypatch.context() as patch:
                    owner, _, name = step.rpartition(".")
                    patch.setattr(getattr(snapshots, owner) if owner else snapshots, name, broken)
                    with pytest.raises(ConnectionError):
                        await commit_batch(work, storage, acme, batch.id, actor=ACTOR)
                found = await ingestion.get_batch(work, acme, batch.id)
                assert (found.status, found.snapshot_id) == (ingestion.BatchStatus.VALIDATED, None), step
            first = await commit_batch(work, storage, acme, batch.id, actor=ACTOR)
            assert await commit_batch(work, storage, acme, batch.id, actor=ACTOR) == first
            assert first.snapshot_id is not None
            snapshot = await ingestion.get_snapshot(work, acme, first.snapshot_id)
        assert snapshot.version == 1 and await rows_of(acme, snapshot) == {("A", date(2026, 1, 5)): 1}

    asyncio.run(scenario())


def test_a_quarantined_batch_makes_no_snapshot(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> dict[str, Any]:
        acme = await new_tenant(tenants, "acme")
        upload = await uploaded(api, acme, b"sku,week,qty\nA,2026-01-05,3\nA,2026-01-05,3\n")
        return await ingested(api, acme, upload["id"], SMALL)

    batch = with_api(scenario)
    assert (batch["status"], batch["snapshot_id"]) == ("quarantined", None)


def test_nobody_can_change_a_snapshot(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, b"sku,week,qty\nA,2026-01-05,1\n")
        for role in (API, WORKER):
            connection = await connect(role, migrated)
            try:
                await connection.execute("SELECT set_config('app.tenant_id', $1, false)", str(acme.tenant_id))
                for table in TABLES:
                    for statement in (f"UPDATE {table} SET rows = 9", f"DELETE FROM {table}", f"TRUNCATE {table}"):  # noqa: S608
                        with pytest.raises(asyncpg.InsufficientPrivilegeError):
                            await connection.execute(statement)
            finally:
                await connection.close()

        settings = load_settings(local_database_role=ADMIN)
        store = ObjectStorage.from_settings(settings)
        changed = pq.read_table(pa.BufferReader(bytes(await store.get(snapshot.files[0].file.key))))
        changed = changed.set_column(
            changed.schema.get_field_index("quantity"), "quantity", pa.array([2.0], pa.float64())
        )
        buffer = io.BytesIO()
        pq.write_table(changed, buffer)
        buffer.seek(0)
        await store.put(snapshot.files[0].file.key, buffer, tags={}, content_type="application/octet-stream")
        with pytest.raises(InvalidLakePath, match="listed"):
            await rows_of(acme, snapshot)

    asyncio.run(scenario())


def test_a_snapshot_lists_only_files_of_its_tenant(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        snapshot = await committed(acme, b"sku,week,qty\nA,2026-01-05,1\n")
        async with runtime(WORKER) as (work, _), work.transaction(acme) as connection:
            await connection.execute(
                text(
                    "INSERT INTO ingestion.demand_snapshot_files SELECT tenant_id, snapshot_id, 99, month,"
                    " first_period, last_period,"
                    " replace(object_key, :mine, :theirs), rows, bytes, sha256, batch_ids"
                    " FROM ingestion.demand_snapshot_files WHERE snapshot_id = :snapshot"
                ),
                {"mine": str(acme.tenant_id), "theirs": str(globex.tenant_id), "snapshot": snapshot.id},
            )

    with pytest.raises(DBAPIError, match="object_key_check"):
        asyncio.run(scenario())


def test_a_downgrade_changes_nothing_while_a_batch_is_committed(migrated: str, tenants: list[TenantContext]) -> None:
    async def commit() -> tuple[TenantContext, ingestion.DemandSnapshot]:
        acme = await new_tenant(tenants, "acme")
        return acme, await committed(acme, b"sku,week,qty\nA,2026-01-05,1\n")

    async def found(context: TenantContext, snapshot_id: uuid.UUID) -> ingestion.DemandSnapshot:
        async with runtime(WORKER) as (work, _):
            return await ingestion.get_snapshot(work, context, snapshot_id)

    acme, snapshot = asyncio.run(commit())
    with pytest.raises(DBAPIError, match="batches_status_check"):
        command.downgrade(alembic_config(), "4e9b6d20c7a5")
    assert asyncio.run(found(acme, snapshot.id)) == snapshot
