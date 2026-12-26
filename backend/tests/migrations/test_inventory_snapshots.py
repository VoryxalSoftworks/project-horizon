"""Inventory snapshots end to end (issue #216), on a migrated throwaway database and the local stack. They carry the
guarantees of demand snapshots (test_demand_snapshots.py); here is what inventory and its own tables add.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import io
import uuid
from collections.abc import Awaitable, Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any

import asyncpg
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_data_quality import staged
from test_demand_snapshots import committed as committed_demand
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
TABLES = ("ingestion.inventory_snapshots", "ingestion.inventory_snapshot_files")
COLUMNS = ("snapshot_date", "item_code", "location_code", "on_hand", "in_transit", "allocated", "blocked")
CANONICAL = ingestion.ColumnMapping(
    dataset="inventory_snapshot",
    columns={name: name for name in COLUMNS},
    grain=Grain(frozenset({"item_code", "location_code"}), "week"),
)
SMALL = ingestion.ColumnMapping(
    dataset="inventory_snapshot",
    columns={"item_code": "sku", "location_code": "branch", "snapshot_date": "week", "on_hand": "qty"},
    grain=Grain(frozenset({"item_code", "location_code"}), "week"),
)
Balances = dict[tuple[str, str, date], float]


def body(*rows: tuple[str, str, int]) -> bytes:
    """Balances at location 01 by default: (item, week, on hand)."""
    return ("sku,branch,week,qty\n" + "".join(f"{item},01,{week},{qty}\n" for item, week, qty in rows)).encode()


async def validated(context: TenantContext, data: bytes, mapping: ingestion.ColumnMapping = SMALL) -> ingestion.Batch:
    """A batch that passed its checks and that no workflow commits."""
    batch = await staged(context, data, mapping)
    async with runtime(WORKER) as (work, storage):
        batch = await validate_batch(work, storage, context, batch.id, actor=ACTOR)
    assert batch.status is ingestion.BatchStatus.VALIDATED
    return batch


async def committed(
    context: TenantContext, data: bytes, mapping: ingestion.ColumnMapping = SMALL
) -> ingestion.InventorySnapshot:
    batch = await validated(context, data, mapping)
    async with runtime(WORKER) as (work, storage):
        batch = await commit_batch(work, storage, context, batch.id, actor=ACTOR)
        assert batch.status is ingestion.BatchStatus.COMMITTED and batch.snapshot_id is not None
        return await ingestion.get_inventory_snapshot(work, context, batch.snapshot_id)


async def balances(context: TenantContext, snapshot: ingestion.InventorySnapshot) -> Balances:
    async with runtime(WORKER) as (_, storage):
        tables = [table async for table in ingestion.read_snapshot(storage, context, snapshot)]
    rows = pa.concat_tables(tables).to_pylist()
    found = {(row["item_code"], row["location_code"], row["snapshot_date"]): row["on_hand"] for row in rows}
    assert len(found) == len(rows) == snapshot.rows
    return found


def test_an_accepted_inventory_upload_becomes_a_snapshot_with_its_rows(
    migrated: str, tenants: list[TenantContext], tmp_path: Path
) -> None:
    write_dataset(resolve("tiny"), tmp_path)
    data = (tmp_path / "canonical/inventory_snapshot.csv").read_bytes()
    source = pq.read_table(tmp_path / "canonical/inventory_snapshot.parquet")

    async def scenario(api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        upload = await uploaded(api, acme, data)
        batch = await ingested(api, acme, upload["id"], CANONICAL)
        assert batch["status"] == "committed"

        async with runtime(WORKER) as (work, storage):
            snapshot = await ingestion.get_inventory_snapshot(work, acme, uuid.UUID(batch["snapshot_id"]))
            table = pa.concat_tables([part async for part in ingestion.read_snapshot(storage, acme, snapshot)])
            with pytest.raises(ingestion.SnapshotNotFound):
                await ingestion.get_inventory_snapshot(work, globex, snapshot.id)
            with pytest.raises(ingestion.SnapshotNotFound):  # a demand run never reads stock by mistake
                await ingestion.get_snapshot(work, acme, snapshot.id)
            with pytest.raises(InvalidLakePath):
                [part async for part in ingestion.read_snapshot(storage, globex, snapshot)]
        async with runtime(API) as (work, _):
            events, _ = await audit.list_events(
                work, acme, audit.EventFilter(action="snapshot.created"), PageParams(10, None)
            )

        assert snapshot.grain == CANONICAL.grain and snapshot.version == 1 and snapshot.base_id is None
        assert str(snapshot.batch_id) == batch["id"] and snapshot.source_batches == (snapshot.batch_id,)
        assert snapshot.rows == source.num_rows == table.num_rows
        order = [(name, "ascending") for name in COLUMNS[:3]]
        assert table.sort_by(order).select(COLUMNS).to_pylist() == source.sort_by(order).select(COLUMNS).to_pylist()
        assert [(event.target_id, event.details["rows"]) for event in events] == [(str(snapshot.id), source.num_rows)]

    with_api(scenario)


def test_a_correction_makes_a_new_inventory_snapshot_and_leaves_the_old_one(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await committed(
            acme, body(("A", "2026-01-05", 1), ("A", "2026-02-02", 2), ("B", "2026-02-02", 3), ("A", "2026-03-02", 5))
        )
        before = await balances(acme, first)

        second = await committed(acme, body(("A", "2026-02-02", 20)))

        assert (second.version, second.base_id, second.rows_replaced) == (2, first.id, 2)
        assert second.window == ingestion.Window(date(2026, 2, 2), date(2026, 2, 2))
        assert await balances(acme, second) == {
            ("A", "01", date(2026, 1, 5)): 1,
            ("A", "01", date(2026, 2, 2)): 20,  # corrected; B has no row in the new window, so it is gone
            ("A", "01", date(2026, 3, 2)): 5,
        }
        assert await balances(acme, first) == before

    asyncio.run(scenario())


def test_inventory_batches_that_commit_at_once_lose_no_rows(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        days = ("2026-01-05", "2026-01-12", "2026-01-19", "2026-02-02")
        batches = [await validated(acme, body(("A", day, n))) for n, day in enumerate(days)]
        async with runtime(WORKER) as (work, storage):
            # Each twice: a slow attempt and the retry that Temporal starts after it.
            done = await asyncio.gather(
                *(commit_batch(work, storage, acme, batch.id, actor=ACTOR) for batch in batches * 2)
            )
            found = [await ingestion.get_inventory_snapshot(work, acme, i) for i in {b.snapshot_id for b in done} if i]
        found.sort(key=lambda snapshot: snapshot.version)

        assert [snapshot.version for snapshot in found] == [1, 2, 3, 4]
        assert [s.base_id for s in found] == [None, *(s.id for s in found[:-1])]
        assert await balances(acme, found[-1]) == {
            ("A", "01", date.fromisoformat(day)): float(n) for n, day in enumerate(days)
        }

    asyncio.run(scenario())


def test_a_failed_inventory_commit_retried_commits_once(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*_: object, **__: object) -> None:
        raise ConnectionError

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        batch = await validated(acme, body(("A", "2026-01-05", 1)))
        async with runtime(WORKER) as (work, storage):
            with monkeypatch.context() as patch:
                patch.setattr(snapshots, "record", broken)  # the last write of the transaction
                with pytest.raises(ConnectionError):
                    await commit_batch(work, storage, acme, batch.id, actor=ACTOR)
            found = await ingestion.get_batch(work, acme, batch.id)
            assert (found.status, found.snapshot_id) == (ingestion.BatchStatus.VALIDATED, None)
            first = await commit_batch(work, storage, acme, batch.id, actor=ACTOR)
            assert await commit_batch(work, storage, acme, batch.id, actor=ACTOR) == first
            assert first.snapshot_id is not None
            snapshot = await ingestion.get_inventory_snapshot(work, acme, first.snapshot_id)
        assert snapshot.version == 1 and await balances(acme, snapshot) == {("A", "01", date(2026, 1, 5)): 1}

    asyncio.run(scenario())


def test_each_inventory_grain_has_its_own_line(migrated: str, tenants: list[TenantContext]) -> None:
    daily = ingestion.ColumnMapping(
        dataset="inventory_snapshot", columns=SMALL.columns, grain=Grain(SMALL.grain.keys, "day")
    )

    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        first = await committed(acme, body(("A", "2026-01-05", 1)))
        batch = await staged(acme, body(("A", "2026-01-06", 7)), daily)
        async with runtime(WORKER) as (work, storage):
            await validate_batch(work, storage, acme, batch.id, actor=ACTOR)
            batch = await commit_batch(work, storage, acme, batch.id, actor=ACTOR)
            assert batch.snapshot_id is not None
            other = await ingestion.get_inventory_snapshot(work, acme, batch.snapshot_id)
        assert (first.version, other.version, other.base_id, other.rows_replaced) == (1, 1, None, 0)

    asyncio.run(scenario())


def test_inventory_and_demand_at_the_same_grain_never_share_a_line(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        stock = await committed(acme, body(("A", "2026-01-05", 1)))
        mapping = ingestion.ColumnMapping(
            dataset="demand_history",
            columns={"item_code": "sku", "location_code": "branch", "period_start": "week", "quantity": "qty"},
            constants={"observation_state": "observed"},
            grain=stock.grain,
        )
        batch = await staged(acme, body(("A", "2026-01-05", 7)), mapping)
        async with runtime(WORKER) as (work, storage):
            await validate_batch(work, storage, acme, batch.id, actor=ACTOR)
            batch = await commit_batch(work, storage, acme, batch.id, actor=ACTOR)
            assert batch.snapshot_id is not None
            demand = await ingestion.get_snapshot(work, acme, batch.snapshot_id)
        assert (demand.version, demand.base_id, demand.rows_replaced, demand.rows) == (1, None, 0, 1)
        assert await balances(acme, stock) == {("A", "01", date(2026, 1, 5)): 1}

    asyncio.run(scenario())


async def listed(api: Api, context: TenantContext, **query: str | int) -> dict[str, Any]:
    response = await api.http.get("/v1/inventory-snapshots", params=query, headers=api.caller(context, VIEWER))
    assert response.status_code == 200, response.text
    found: dict[str, Any] = response.json()
    return found


def test_the_api_lists_the_inventory_snapshots_the_newest_first(migrated: str, tenants: list[TenantContext]) -> None:
    daily = ingestion.ColumnMapping(
        dataset="inventory_snapshot", columns=SMALL.columns, grain=Grain(SMALL.grain.keys, "day")
    )

    async def scenario(api: Api) -> None:
        acme = await new_tenant(tenants, "acme")
        assert await listed(api, acme) == {"items": [], "next_cursor": None}
        first = await committed(acme, body(("A", "2026-01-05", 1), ("A", "2026-02-02", 2)))
        batch = await staged(acme, body(("A", "2026-01-06", 7)), daily)
        async with runtime(WORKER) as (work, storage):
            await validate_batch(work, storage, acme, batch.id, actor=ACTOR)
            other = (await commit_batch(work, storage, acme, batch.id, actor=ACTOR)).snapshot_id
        second = await committed(acme, body(("A", "2026-03-02", 20)))  # keeps the balances before its own

        page = await listed(api, acme)
        assert page["next_cursor"] is None
        keys = ["item_code", "location_code"]
        assert [
            (one["id"], one["grain"], one["version"], one["first_day"], one["last_day"]) for one in page["items"]
        ] == [
            (str(second.id), {"keys": keys, "bucket": "week"}, 2, "2026-01-05", "2026-03-02"),
            (str(other), {"keys": keys, "bucket": "day"}, 1, "2026-01-06", "2026-01-06"),
            (str(first.id), {"keys": keys, "bucket": "week"}, 1, "2026-01-05", "2026-02-02"),
        ]
        assert datetime.fromisoformat(page["items"][0]["created_at"]) == second.created_at

        start = await listed(api, acme, limit=2)
        rest = await listed(api, acme, limit=2, cursor=start["next_cursor"])
        assert start["items"] + rest["items"] == page["items"] and rest["next_cursor"] is None

    with_api(scenario)


def test_a_tenant_lists_only_its_own_inventory_snapshots(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(api: Api) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        mine = await committed(acme, body(("A", "2026-01-05", 1), ("A", "2026-01-12", 1)))
        assert (await listed(api, globex))["items"] == []
        theirs = await committed(globex, body(("A", "2026-02-02", 2)))
        latest = await committed(acme, body(("A", "2026-01-19", 1)))
        assert [one["id"] for one in (await listed(api, acme))["items"]] == [str(latest.id), str(mine.id)]
        assert [one["id"] for one in (await listed(api, globex))["items"]] == [str(theirs.id)]
        # A cursor of acme's list, before all of these, only says where globex's own list starts.
        cursor = (await listed(api, acme, limit=1))["next_cursor"]
        assert [one["id"] for one in (await listed(api, globex, cursor=cursor))["items"]] == [str(theirs.id)]

    with_api(scenario)


def test_nobody_can_change_an_inventory_snapshot(migrated: str, tenants: list[TenantContext], connect: Connect) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        await committed(acme, body(("A", "2026-01-05", 1)))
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

    asyncio.run(scenario())


def test_a_reader_refuses_an_inventory_file_that_does_not_match(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        snapshot = await committed(acme, body(("A", "2026-01-05", 1)))
        store = ObjectStorage.from_settings(load_settings(local_database_role=ADMIN))
        changed = pq.read_table(pa.BufferReader(bytes(await store.get(snapshot.files[0].file.key))))
        changed = changed.set_column(changed.schema.get_field_index("on_hand"), "on_hand", pa.array([2.0]))
        buffer = io.BytesIO()
        pq.write_table(changed, buffer)
        buffer.seek(0)
        await store.put(snapshot.files[0].file.key, buffer, tags={}, content_type="application/octet-stream")
        with pytest.raises(InvalidLakePath, match="listed"):
            await balances(acme, snapshot)

    asyncio.run(scenario())


def test_an_inventory_snapshot_lists_only_files_of_its_tenant(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        snapshot = await committed(acme, body(("A", "2026-01-05", 1)))
        async with runtime(WORKER) as (work, _), work.transaction(globex) as connection:
            seen = await connection.execute(text("SELECT count(*) FROM ingestion.inventory_snapshot_files"))
            assert seen.scalar_one() == 0  # another tenant's rows do not exist for it
        async with runtime(WORKER) as (work, _), work.transaction(acme) as connection:
            await connection.execute(
                text(
                    "INSERT INTO ingestion.inventory_snapshot_files SELECT tenant_id, snapshot_id, 99, month,"
                    " first_period, last_period,"
                    " replace(object_key, :mine, :theirs), rows, bytes, sha256, batch_ids"
                    " FROM ingestion.inventory_snapshot_files WHERE snapshot_id = :snapshot"
                ),
                {"mine": str(acme.tenant_id), "theirs": str(globex.tenant_id), "snapshot": snapshot.id},
            )

    with pytest.raises(DBAPIError, match="object_key_check"):
        asyncio.run(scenario())


def test_a_downgrade_changes_nothing_while_a_batch_is_committed(migrated: str, tenants: list[TenantContext]) -> None:
    async def commit() -> tuple[TenantContext, ingestion.InventorySnapshot]:
        acme = await new_tenant(tenants, "acme")
        await committed_demand(acme, b"sku,week,qty\nA,2026-01-05,1\n")  # a demand commit does not block it
        return acme, await committed(acme, body(("A", "2026-01-05", 1)))

    async def found(context: TenantContext, snapshot_id: uuid.UUID) -> ingestion.InventorySnapshot:
        async with runtime(WORKER) as (work, _):
            return await ingestion.get_inventory_snapshot(work, context, snapshot_id)

    acme, snapshot = asyncio.run(commit())
    with pytest.raises(DBAPIError, match="batches_downgrade_check"):
        command.downgrade(alembic_config(), "b7d3e1f0a964")
    assert asyncio.run(found(acme, snapshot.id)) == snapshot
