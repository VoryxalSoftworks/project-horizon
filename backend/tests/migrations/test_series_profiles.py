"""Classes and corrections of a demand snapshot, stored per series and run (issue #24), with the stockouts that
an inventory snapshot finds (issue #230), on a migrated throwaway database and the local stack. Run `make up`
first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest
from test_data_quality import CANONICAL, SMALL, staged
from test_demand_snapshots import committed, rows_of
from test_ingestion import ACTOR, new_tenant, runtime
from test_inventory_snapshots import body as balances
from test_inventory_snapshots import committed as committed_inventory
from test_master_data_commit import LAUNCHED
from test_master_data_commit import committed as committed_master_data

from horizon.core.db_roles import WORKER
from horizon.core.lake import InvalidLakePath, TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting import api as forecasting
from horizon.modules.forecasting.application.run_tables import read_run_table
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application.quality import validate_batch
from horizon.modules.ingestion.application.snapshots import commit_batch
from horizon.synthetic import resolve, write_dataset

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

FIRST = date(2026, 1, 5)
WEEKS = 30


def history(spike: int = 40, low: int | None = None) -> bytes:
    """A steady item with one spike, and one that sells every third week. In week `low` A sells 2."""
    rows = ["sku,week,qty"]
    for number in range(WEEKS):
        week = FIRST + timedelta(days=7 * number)
        sold = 2 if number == low else spike if number == 15 else 10 + number % 2
        rows.append(f"A,{week},{sold}")
        rows.append(f"B,{week},{0 if number % 3 else 6}")
    return ("\n".join(rows) + "\n").encode()


# Profiling alone, without the run's calendar step: no event explains a peak (#231, test_event_peaks).
NO_EVENTS = forecasting.CleansingSettings(respect_events=False)


def inputs(snapshot_id: uuid.UUID, weeks: int = WEEKS) -> forecasting.ProfilingInputs:
    return forecasting.ProfilingInputs(
        snapshot_id, as_of=FIRST + timedelta(days=7 * weeks), window=WEEKS, cleansing=NO_EVENTS
    )


def week(number: int) -> date:
    return FIRST + timedelta(days=7 * number)


def same(first: pa.Table, second: pa.Table) -> bool:
    """Equal rows; the metadata names each table's own inputs."""
    return first.replace_schema_metadata(None).equals(second.replace_schema_metadata(None))


def run(tenants: list[TenantContext], scenario: Callable[..., Awaitable[None]]) -> None:
    async def main() -> None:
        acme = await new_tenant(tenants, "acme")
        async with runtime(WORKER) as (work, storage):
            await scenario(work, storage, acme)

    asyncio.run(main())


def test_classes_and_corrections_are_stored_per_series_and_run(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history())
        run_id, earlier = uuid.uuid4(), uuid.uuid4()
        await forecasting.profile_series(work, storage, acme, run_id, inputs(snapshot.id))
        await forecasting.profile_series(work, storage, acme, earlier, inputs(snapshot.id, weeks=15))

        profiles = (await forecasting.read_profiles(storage, acme, run_id)).to_pylist()
        assert [(p["item_code"], p["location_code"], p["demand_class"], p["outliers"]) for p in profiles] == [
            ("A", None, "smooth", 1),
            ("B", None, "intermittent", 0),
        ]
        assert profiles[1]["adi"] == 3.0 and profiles[1]["cv2"] == 0.0 and profiles[1]["demand_periods"] == 10
        assert (profiles[0]["first_period"], profiles[0]["last_period"]) == (FIRST, FIRST + timedelta(days=7 * 29))

        (correction,) = (await forecasting.read_corrections(storage, acme, run_id)).to_pylist()
        assert correction["item_code"] == "A" and correction["period_start"] == FIRST + timedelta(days=7 * 15)
        assert correction["reason"] == "outlier" and correction["recorded_quantity"] == 40.0
        assert 10 <= correction["expected_quantity"] <= 11
        assert correction["corrected_quantity"] == correction["limit_quantity"] < 25

        # A run whose as-of date is before the spike knows nothing of it.
        assert (await forecasting.read_corrections(storage, acme, earlier)).num_rows == 0
        early = (await forecasting.read_profiles(storage, acme, earlier)).to_pylist()
        assert early[0]["observed_periods"] == 15

    run(tenants, scenario)


def test_a_repeated_run_changes_nothing_and_other_inputs_are_refused(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history())
        run_id, asked = uuid.uuid4(), inputs(snapshot.id)
        write = TenantLake.write_table

        async def fails_on_profiles(lake: TenantLake, prefix: object, table: pa.Table) -> list[str]:
            if "demand_class" in table.column_names:
                raise ConnectionError
            return await write(lake, prefix, table)  # type: ignore[arg-type]

        with monkeypatch.context() as patch:
            patch.setattr(TenantLake, "write_table", fails_on_profiles)
            with pytest.raises(ConnectionError):
                await forecasting.profile_series(work, storage, acme, run_id, asked)
        for _ in range(2):  # the retry finishes it, and one more finds nothing to do
            await forecasting.profile_series(work, storage, acme, run_id, asked)
        assert (await forecasting.read_profiles(storage, acme, run_id)).num_rows == 2
        assert (await forecasting.read_corrections(storage, acme, run_id)).num_rows == 1

        later = await committed(acme, history(spike=11))
        for changed in (
            replace(asked, snapshot_id=later.id),
            replace(asked, cleansing=replace(NO_EVENTS, outlier_k=5)),
        ):
            with pytest.raises(forecasting.RunInputsChanged):
                await forecasting.profile_series(work, storage, acme, run_id, changed)

    run(tenants, scenario)


def test_another_tenant_reads_and_profiles_nothing_of_it(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        globex = await new_tenant(tenants, "globex")
        snapshot = await committed(acme, history())
        run_id = uuid.uuid4()
        await forecasting.profile_series(work, storage, acme, run_id, inputs(snapshot.id))
        with pytest.raises(InvalidLakePath, match="no finished table"):
            await forecasting.read_profiles(storage, globex, run_id)
        with pytest.raises(ingestion.SnapshotNotFound):
            await forecasting.profile_series(work, storage, globex, run_id, inputs(snapshot.id))

    run(tenants, scenario)


def test_a_full_grain_snapshot_is_profiled_whole(migrated: str, tenants: list[TenantContext], tmp_path: Path) -> None:
    write_dataset(resolve("tiny"), tmp_path)
    source = pq.read_table(tmp_path / "canonical/demand_history.parquet")
    keys = sorted(CANONICAL.grain.keys) if CANONICAL.grain else []

    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        batch = await staged(acme, (tmp_path / "canonical/demand_history.csv").read_bytes(), CANONICAL)
        await validate_batch(work, storage, acme, batch.id, actor=ACTOR)
        batch = await commit_batch(work, storage, acme, batch.id, actor=ACTOR)
        assert batch.snapshot_id is not None
        run_id, last = uuid.uuid4(), max(source["period_start"].to_pylist())
        asked = forecasting.ProfilingInputs(
            batch.snapshot_id, as_of=last + timedelta(days=7), window=260, cleansing=NO_EVENTS
        )
        await forecasting.profile_series(work, storage, acme, run_id, asked)

        profiles = await forecasting.read_profiles(storage, acme, run_id)
        assert profiles.num_rows == source.group_by(keys).aggregate([]).num_rows
        states = source["observation_state"].to_pylist()
        assert sum(profiles["observed_periods"].to_pylist()) == states.count("observed")
        assert sum(profiles["censored_periods"].to_pylist()) == states.count("censored")
        corrections = await forecasting.read_corrections(storage, acme, run_id)
        reasons = corrections["reason"].to_pylist()
        assert reasons.count("stockout") == sum(profiles["stockouts"].to_pylist()) > 0
        stockouts = corrections.filter(pc.equal(corrections["reason"], "stockout"))
        assert set(stockouts["found_by"].to_pylist()) == {"tenant"}  # marked by the file, with no inventory given

    run(tenants, scenario)


assert SMALL.grain is not None  # `history` is at its grain: item and week


def test_inventory_stockouts_are_recorded_and_the_snapshot_is_unchanged(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history(low=22))
        stored = await rows_of(acme, snapshot)
        inventory = await committed_inventory(acme, balances(("A", week(22), 0), ("A", week(10), 5)))
        run_id = uuid.uuid4()
        await forecasting.profile_series(
            work, storage, acme, run_id, replace(inputs(snapshot.id), inventory_snapshot_id=inventory.id)
        )

        corrections = (await forecasting.read_corrections(storage, acme, run_id)).to_pylist()
        found = [(c["item_code"], c["period_start"], c["reason"], c["found_by"]) for c in corrections]
        assert found == [("A", week(15), "outlier", None), ("A", week(22), "stockout", "inventory")]
        assert corrections[1]["recorded_quantity"] == 2.0 and corrections[1]["corrected_quantity"] > 9
        profiles = (await forecasting.read_profiles(storage, acme, run_id)).to_pylist()
        assert [(p["item_code"], p["censored_periods"], p["stockouts"]) for p in profiles] == [("A", 1, 1), ("B", 0, 0)]

        # The demand snapshot is the one that was committed, row for row.
        assert await ingestion.get_snapshot(work, acme, snapshot.id) == snapshot
        assert await rows_of(acme, snapshot) == stored

    run(tenants, scenario)


def test_later_inventory_changes_nothing(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history(low=22))
        known = await committed_inventory(acme, balances(("A", week(22), 0)))
        # Empty shelves after the as-of date, weeks 30 and on: no period of the run has ended by then.
        later = await committed_inventory(acme, balances(*[("A", week(n), 0) for n in range(WEEKS, WEEKS + 6)]))
        assert later.rows > known.rows
        first, second = uuid.uuid4(), uuid.uuid4()
        for run_id, inventory in ((first, known), (second, later)):
            asked = replace(inputs(snapshot.id), inventory_snapshot_id=inventory.id)
            await forecasting.profile_series(work, storage, acme, run_id, asked)

        assert same(*[await forecasting.read_profiles(storage, acme, r) for r in (first, second)])
        assert same(*[await forecasting.read_corrections(storage, acme, r) for r in (first, second)])

    run(tenants, scenario)


def test_without_inventory_results_are_unchanged(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history(low=22))
        elsewhere = await committed_inventory(acme, balances(("Z", week(22), 0)))  # an item with no demand here
        alone, other = uuid.uuid4(), uuid.uuid4()
        await forecasting.profile_series(work, storage, acme, alone, inputs(snapshot.id))
        asked = replace(inputs(snapshot.id), inventory_snapshot_id=elsewhere.id)
        await forecasting.profile_series(work, storage, acme, other, asked)

        assert same(*[await forecasting.read_profiles(storage, acme, r) for r in (alone, other)])
        corrections = [await forecasting.read_corrections(storage, acme, r) for r in (alone, other)]
        assert same(*corrections)
        assert set(corrections[0]["found_by"].to_pylist()) == {None}  # A's week 22 stays an observed sale

        # A run without inventory has the inputs it had before inventory could be given.
        assert b"inventory" not in inputs(snapshot.id).as_json()
        with pytest.raises(forecasting.RunInputsChanged):
            await forecasting.profile_series(work, storage, acme, alone, asked)

    run(tenants, scenario)


# ---- items that are no longer sold (#361) ------------------------------------------------------------------ #

GONE = 22  # the first week in which A has no stock and no sales


def history_until(gone: int = GONE) -> bytes:
    rows = [f"A,{week(n)},{0 if n >= gone else 10 + n % 2}\nB,{week(n)},{0 if n % 3 else 6}" for n in range(WEEKS)]
    return ("\n".join(["sku,week,qty", *rows]) + "\n").encode()


def master_data(status: str) -> bytes:
    return f"sku,name,unit,status\nA,Anvil,UN,{status}\nB,Bolt,UN,active\n".encode()


EMPTY = [("A", week(n), 0) for n in range(GONE, WEEKS)]


async def stockouts_of(storage: ObjectStorage, context: TenantContext, run_id: uuid.UUID) -> list[date]:
    rows = (await forecasting.read_corrections(storage, context, run_id)).to_pylist()
    return [row["period_start"] for row in rows if row["reason"] == "stockout"]


def test_a_discontinued_item_keeps_its_recorded_demand(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history_until())
        inventory = await committed_inventory(acme, balances(*EMPTY))
        asked = replace(inputs(snapshot.id), inventory_snapshot_id=inventory.id)
        for status, expected in (("active", [day for _, day, _ in EMPTY]), ("discontinued", [])):
            await committed_master_data(acme, master_data(status))
            run_id = uuid.uuid4()
            await forecasting.profile_series(work, storage, acme, run_id, asked)
            assert await stockouts_of(storage, acme, run_id) == expected
            profiles = (await forecasting.read_profiles(storage, acme, run_id)).to_pylist()
            assert [p["censored_periods"] for p in profiles] == [len(expected), 0]

    run(tenants, scenario)


def test_a_retry_reads_the_items_the_run_recorded(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history_until())
        inventory = await committed_inventory(acme, balances(*EMPTY))
        asked = replace(inputs(snapshot.id), inventory_snapshot_id=inventory.id)
        await committed_master_data(acme, master_data("discontinued"))
        run_id, real = uuid.uuid4(), TenantLake.write_table

        async def only_the_items(lake: TenantLake, prefix: object, table: pa.Table) -> list[str]:
            if "last_day_sold" not in table.column_names:
                raise ConnectionError
            return await real(lake, prefix, table)  # type: ignore[arg-type]

        with monkeypatch.context() as patch:
            patch.setattr(TenantLake, "write_table", only_the_items)
            with pytest.raises(ConnectionError):
                await forecasting.profile_series(work, storage, acme, run_id, asked)
        await committed_master_data(acme, master_data("active"))  # sold again, after the run read it
        names = await forecasting.profile_series(work, storage, acme, run_id, asked)
        assert names == ["items_not_sold", "item_launches", "corrections", "profiles"]
        assert await stockouts_of(storage, acme, run_id) == []

        alone = uuid.uuid4()
        assert await forecasting.profile_series(work, storage, acme, alone, inputs(snapshot.id)) == names[2:]
        for name in names[:2]:
            with pytest.raises(InvalidLakePath, match="no finished table"):  # nothing read, nothing recorded
                await read_run_table(storage, acme, alone, name)

    run(tenants, scenario)


# ---- items not launched yet (#388) ------------------------------------------------------------------------- #

LAUNCH = 8  # the first week in which A has stock and sales


def history_from(launch: int = LAUNCH) -> bytes:
    rows = [f"A,{week(n)},{0 if n < launch else 10 + n % 2}\nB,{week(n)},{0 if n % 3 else 6}" for n in range(WEEKS)]
    return ("\n".join(["sku,week,qty", *rows]) + "\n").encode()


def launch_data(launch: date | None) -> bytes:
    return f"sku,name,unit,status,launch\nA,Anvil,UN,active,{launch or ''}\nB,Bolt,UN,active,\n".encode()


NOT_YET = [("A", week(n), 0) for n in range(LAUNCH)]


def test_an_item_keeps_its_recorded_demand_before_its_launch(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history_from())
        inventory = await committed_inventory(acme, balances(*NOT_YET))
        asked = replace(inputs(snapshot.id), inventory_snapshot_id=inventory.id)
        weeks = [day for _, day, _ in NOT_YET]
        for launch, censored in ((None, 8), (week(0), 8), (week(5), 3), (week(LAUNCH), 0)):
            await committed_master_data(acme, launch_data(launch), LAUNCHED)
            run_id = uuid.uuid4()
            await forecasting.profile_series(work, storage, acme, run_id, asked)
            profiles = (await forecasting.read_profiles(storage, acme, run_id)).to_pylist()
            assert [p["censored_periods"] for p in profiles] == [censored, 0]
            filled = await stockouts_of(storage, acme, run_id)
            assert set(filled) <= set(weeks[LAUNCH - censored :])
            assert len(filled) == censored or launch == week(5)  # beside zeros that count, a fill may be zero too

    run(tenants, scenario)


def test_a_retry_reads_the_launches_the_run_recorded(
    migrated: str, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(work: UnitOfWork, storage: ObjectStorage, acme: TenantContext) -> None:
        snapshot = await committed(acme, history_from())
        inventory = await committed_inventory(acme, balances(*NOT_YET))
        asked = replace(inputs(snapshot.id), inventory_snapshot_id=inventory.id)
        await committed_master_data(acme, launch_data(week(LAUNCH)), LAUNCHED)
        run_id, real = uuid.uuid4(), TenantLake.write_table

        async def only_the_dates(lake: TenantLake, prefix: object, table: pa.Table) -> list[str]:
            if not {"last_day_sold", "launch_date"} & set(table.column_names):
                raise ConnectionError
            return await real(lake, prefix, table)  # type: ignore[arg-type]

        with monkeypatch.context() as patch:
            patch.setattr(TenantLake, "write_table", only_the_dates)
            with pytest.raises(ConnectionError):
                await forecasting.profile_series(work, storage, acme, run_id, asked)
        await committed_master_data(acme, launch_data(None), LAUNCHED)  # corrected after the run read it
        await forecasting.profile_series(work, storage, acme, run_id, asked)
        assert await stockouts_of(storage, acme, run_id) == []
        recorded = await read_run_table(storage, acme, run_id, "item_launches")
        assert recorded.to_pylist() == [{"item_code": "A", "launch_date": week(LAUNCH)}]

    run(tenants, scenario)
