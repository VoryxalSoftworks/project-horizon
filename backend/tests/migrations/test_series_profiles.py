"""Classes and corrections of a demand snapshot, stored per series and run (issue #24), on a migrated throwaway
database and the local stack. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from test_data_quality import CANONICAL, SMALL, staged
from test_demand_snapshots import committed
from test_ingestion import ACTOR, new_tenant, runtime

from horizon.core.db_roles import WORKER
from horizon.core.lake import InvalidLakePath, TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting import api as forecasting
from horizon.modules.ingestion import api as ingestion
from horizon.modules.ingestion.application.quality import validate_batch
from horizon.modules.ingestion.application.snapshots import commit_batch
from horizon.synthetic import resolve, write_dataset

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

FIRST = date(2026, 1, 5)
WEEKS = 30


def history(spike: int = 40) -> bytes:
    """A steady item with one spike, and one that sells every third week."""
    rows = ["sku,week,qty"]
    for number in range(WEEKS):
        week = FIRST + timedelta(days=7 * number)
        rows.append(f"A,{week},{spike if number == 15 else 10 + number % 2}")
        rows.append(f"B,{week},{0 if number % 3 else 6}")
    return ("\n".join(rows) + "\n").encode()


# Profiling alone, without the run's calendar step: no event explains a peak (#231, test_event_peaks).
NO_EVENTS = forecasting.CleansingSettings(respect_events=False)


def inputs(snapshot_id: uuid.UUID, weeks: int = WEEKS) -> forecasting.ProfilingInputs:
    return forecasting.ProfilingInputs(
        snapshot_id, as_of=FIRST + timedelta(days=7 * weeks), window=WEEKS, cleansing=NO_EVENTS
    )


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

    run(tenants, scenario)


assert SMALL.grain is not None  # `history` is at its grain: item and week
