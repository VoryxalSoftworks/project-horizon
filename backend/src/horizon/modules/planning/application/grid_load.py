"""Load what the grid reads for a plan version into ClickHouse (issue #414, 02-data-platform §4.3): the point forecast
of its run by series, and the members of its hierarchy versions. Each run and each version is loaded once, checked, and
recorded in `planning.grid_loads`, whatever the number of plans that use it. A repeat loads what is missing. A run
loaded before its series were ordered by code is loaded once more, for the next plan on it, and read where it was
until that is recorded."""

from __future__ import annotations

import io
from collections.abc import Awaitable, Callable, Sequence
from datetime import date
from typing import Protocol
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq

from horizon.core.clickhouse import ClickHouse, TenantIdentities
from horizon.core.clickhouse_loads import TENANT, ProjectionMismatch
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.catalog.api import read_hierarchy_members_in
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import YEAR
from horizon.modules.planning.domain.errors import PlanVersionNotFound
from horizon.modules.planning.domain.grid import Bucket, step
from horizon.modules.planning.infrastructure import grid_loads_table, versions_table
from horizon.modules.planning.infrastructure.grid_loads_table import RunPeriods

Beat = Callable[[], None]


class LoadedRun(Protocol):
    """What the forecasting module says of a run it loaded (`forecasting.api.GridSeries`)."""

    @property
    def series(self) -> int: ...
    @property
    def first_period(self) -> date: ...
    @property
    def periods(self) -> int: ...
    @property
    def bucket(self) -> str: ...
    @property
    def demand_types(self) -> Sequence[str]: ...
    @property
    def by_code(self) -> bool: ...


# `forecasting.api.load_grid_series`. The worker passes it in: that module needs the `ml` group, which the API, where
# this one also runs, does not have.
LoadRun = Callable[
    [UnitOfWork, ObjectStorage, ClickHouse, TenantIdentities, TenantContext, UUID, Beat], Awaitable[LoadedRun]
]
# `forecasting.api.load_grid_history`: of the run, with its forecast table, the first period to load, the one to stop
# before and how many they are.
LoadHistory = Callable[
    [UnitOfWork, ObjectStorage, ClickHouse, TenantIdentities, TenantContext, UUID, str, date, date, int, Beat],
    Awaitable[int],
]


async def load_grid(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    version_id: UUID,
    *,
    load_run: LoadRun,
    beat: Beat = lambda: None,
) -> None:
    """Load the plan version's run and hierarchy versions, those that are not there. Raises `PlanVersionNotFound`, or
    what a load raises."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
        if version is None:
            raise PlanVersionNotFound("no such plan version")
        hierarchies = set((await versions_table.hierarchy_version_ids(connection, version_id)).values())
        missing = hierarchies - await grid_loads_table.loaded_hierarchies(connection, hierarchies)
        run = await grid_loads_table.get_run_periods(connection, version.run_id)
    for hierarchy_version_id in sorted(missing):
        await load_hierarchy(unit_of_work, clickhouse, identities, context, hierarchy_version_id)
        beat()
    if run is None or (clickhouse.by_code and not run.by_code):
        loaded = await load_run(unit_of_work, storage, clickhouse, identities, context, version.run_id, beat)
        types = tuple(DemandType(one) for one in loaded.demand_types)
        periods = RunPeriods(loaded.first_period, loaded.periods, Bucket(loaded.bucket), types, loaded.by_code)
        async with unit_of_work.transaction(context) as connection:
            await grid_loads_table.record_run(connection, context.tenant_id, version.run_id, loaded.series, periods)


async def load_history(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    clickhouse: ClickHouse,
    identities: TenantIdentities,
    context: TenantContext,
    version_id: UUID,
    *,
    load: LoadHistory,
    beat: Beat = lambda: None,
) -> None:
    """Load what the series of the plan version's run sold in the last year before it, unless it is there. After
    `load_grid`, and apart from it: only the edits that are shared by history need it (issue #107)."""
    async with unit_of_work.transaction(context) as connection:
        version = await versions_table.get_version(connection, version_id)
        run = None if version is None else await grid_loads_table.get_run_periods(connection, version.run_id)
    if version is None or run is None:
        raise PlanVersionNotFound("no such plan version, or its run is not loaded")
    if run.history:
        return
    periods = YEAR[run.bucket]
    since = step(run.first, -periods, run.bucket)
    asked = (unit_of_work, storage, clickhouse, identities, context, version.run_id)
    series = await load(*asked, run.forecast_table, since, run.first, periods, beat)
    async with unit_of_work.transaction(context) as connection:
        await grid_loads_table.record_history(connection, version.run_id, series)


async def load_hierarchy(
    unit_of_work: UnitOfWork, clickhouse: ClickHouse, identities: TenantIdentities, context: TenantContext, id_: UUID
) -> None:
    """Load a hierarchy version and record it. One that is there already is counted again, and not sent."""
    members = await _load_members(unit_of_work, clickhouse, identities, context, id_)
    async with unit_of_work.transaction(context) as connection:
        await grid_loads_table.record_hierarchy(connection, context.tenant_id, id_, members)


async def _load_members(
    unit_of_work: UnitOfWork, clickhouse: ClickHouse, identities: TenantIdentities, context: TenantContext, id_: UUID
) -> int:
    """All of the version's members in one insert of one block, so they are there whole or not at all. Two loads at
    once send the same insert, and ClickHouse keeps one (its deduplication token)."""
    async with unit_of_work.transaction(context) as connection:
        members = await read_hierarchy_members_in(connection, id_)
    reader = await identities.reader(context.tenant_id)

    async def held() -> int:
        sql = "SELECT count() AS n FROM hierarchy_members WHERE hierarchy_version_id = {version:UUID}"
        (row,) = await clickhouse.query(reader, sql, {"version": id_})
        return int(str(row["n"]))

    if members and not await held():
        rows = pa.table(
            {"member_code": [code for code, _ in members], "nodes": [list(nodes) for _, nodes in members]},
            schema=pa.schema([("member_code", pa.string()), ("nodes", pa.list_(pa.string()))]),
        )
        body = io.BytesIO()
        pq.write_table(rows, body, row_group_size=len(members))
        block = len(members) + 1
        await clickhouse.insert(
            await identities.batch(context.tenant_id),
            "INSERT INTO hierarchy_members (tenant_id, hierarchy_version_id, member_code, nodes) "  # noqa: S608 - a constant
            f"SELECT {TENANT}, {{version:UUID}}, member_code, nodes "
            "FROM input('member_code String, nodes Array(String)') FORMAT Parquet",
            body.getbuffer(),
            {"version": id_},
            {
                "insert_deduplication_token": f"{context.tenant_id}:{id_}",
                "max_insert_threads": 1,
                "max_insert_block_size": block,
                "min_insert_block_size_rows": block,
                "min_insert_block_size_bytes": 0,
            },
        )
    if await held() != len(members):
        raise ProjectionMismatch(f"hierarchy version {id_}: ClickHouse does not hold its members")
    return len(members)
