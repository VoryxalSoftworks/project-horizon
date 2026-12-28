"""Compare the tenant's frozen plans with what was sold since (issue #32, 05-planning-engine §6): the worker's side.
Only the worker imports it: the API's image has no numpy.

The worker goes through the series a slice at a time and adds up the errors of each level. The nodes of most levels
have series in many slices, so what a slice has of them goes to the temporary disk, spread by a hash of the node, and is
added up a part of the nodes at a time. Neither ClickHouse nor the worker holds the plan."""

from __future__ import annotations

import asyncio
import io
import logging
import tempfile
import zlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from horizon.core.clickhouse import RETRYABLE, ClickHouse, ClickHouseError, Serving, TenantIdentities, Value
from horizon.core.clickhouse_loads import ProjectionMismatch
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.catalog.api import read_hierarchy_level_counts_in
from horizon.modules.ingestion import api as ingestion
from horizon.modules.planning.application.fva import SnapshotOfRun
from horizon.modules.planning.domain.edits import tolerance
from horizon.modules.planning.domain.fva import (
    OLDEST,
    Counted,
    Key,
    LevelResult,
    Measured,
    counted,
    is_due,
    settles_at,
    turns_of,
)
from horizon.modules.planning.domain.fva_errors import Added, Nodes, Places, Tally, grouped
from horizon.modules.planning.domain.grid import Bucket, Hierarchy, Level, step
from horizon.modules.planning.infrastructure import (
    adjustments_table,
    fva_reads,
    fva_table,
    grid_loads_table,
    versions_table,
)
from horizon.modules.planning.infrastructure.edit_reads import Slice
from horizon.modules.planning.infrastructure.fva_reads import CENSORED, MISSING, OBSERVED, Compared
from horizon.modules.planning.infrastructure.fva_table import FrozenPlan
from horizon.modules.planning.infrastructure.lock_reads import MEMBER

Codes = npt.NDArray[np.str_]
Beat = Callable[[], None]
LoadPlan = Callable[[TenantContext, UUID], Awaitable[None]]

logger = logging.getLogger(__name__)

NODES_AT_ONCE = 200_000  # of a level, about, when what the slices have of them is added up
ITEMS = Level(Hierarchy.PRODUCT, 1)


@dataclass(frozen=True, slots=True)
class Stores:
    unit_of_work: UnitOfWork
    storage: ObjectStorage
    clickhouse: ClickHouse
    identities: TenantIdentities


async def measure_plans(
    stores: Stores,
    context: TenantContext,
    *,
    now: datetime,
    load: LoadPlan,
    snapshot_of_run: SnapshotOfRun,
    beat: Beat = lambda: None,
) -> int:
    """Measure each frozen plan that is due and has newer actuals, one after the other, and count them. `load` puts
    what the grid reads of a plan in the serving store, where it is not there. A plan that fails does not stop the
    others: raises a failure after them, one that asking again may not get before any other."""
    async with stores.unit_of_work.transaction(context) as connection:
        plan_ids = await fva_table.frozen_since(connection, now - OLDEST)
    failures: list[Exception] = []
    done = 0
    for plan_id in plan_ids:
        try:
            await load(context, plan_id)
            async with stores.unit_of_work.transaction(context) as connection:
                plan = await fva_table.get_frozen(connection, plan_id)
            if plan is None:  # deleted meanwhile
                continue
            settles = settles_at(plan.run.first, plan.run.periods, plan.run.bucket)
            if is_due(settles, None if plan.measured is None else plan.measured.measured_at, now):
                done += await measure_plan(stores, context, plan, now=now, snapshot_of_run=snapshot_of_run, beat=beat)
        except Exception as error:
            logger.error("a plan was not measured", extra={"plan_version_id": str(plan_id)}, exc_info=error)
            failures.append(error)
        beat()
    if failures:
        raise next((one for one in failures if _passes(one)), failures[0])
    return done


def _passes(error: Exception) -> bool:
    return isinstance(error, ClickHouseError) and error.code in RETRYABLE


async def measure_plan(
    stores: Stores,
    context: TenantContext,
    plan: FrozenPlan,
    *,
    now: datetime,
    snapshot_of_run: SnapshotOfRun,
    beat: Beat = lambda: None,
) -> bool:
    """Compare the plan with the newest demand snapshot of its grain, and put the result in the place of the earlier
    one: whether it did. Nothing changes when the plan was compared with that snapshot, or has no period that
    counts. Raises ProjectionMismatch when ClickHouse does not have the plan's series, nodes and edits whole."""
    work = stores.unit_of_work
    made_from = await ingestion.get_snapshot(work, context, await snapshot_of_run(work, context, plan.run_id))
    snapshot = await ingestion.latest_demand_snapshot(work, context, made_from.grain)
    if snapshot is None or (plan.measured is not None and snapshot.version <= plan.measured.snapshot_version):
        return False
    async with work.transaction(context) as connection:
        version = await versions_table.get_version(connection, plan.id)
        if version is None or version.published_at is None:
            return False
        made_with = await versions_table.hierarchy_version_ids(connection, plan.id)
        level_counts = await read_hierarchy_level_counts_in(connection, made_with.values())
        adjusters, turns = turns_of(await adjustments_table.applied_edits(connection, plan.id))
        progress = await adjustments_table.progress(connection, plan.id)
        members = await grid_loads_table.loaded_members(connection, made_with.values())
    run = plan.run
    last = max((file.periods.last for file in snapshot.files), default=None)
    span = counted(
        run.first, run.periods, run.bucket, published=version.published_at, until=snapshot.created_at, last=last
    )
    if span is None:
        return False
    await ingestion.load_history(stores.storage, stores.clickhouse, stores.identities, context, snapshot, beat)
    first = step(run.first, span.skipped, run.bucket)
    counts = {name: level_counts.get(id_, 1) for name, id_ in made_with.items()}
    levels = {Hierarchy(name): (id_, counts[name]) for name, id_ in made_with.items() if counts[name] > 1}
    ask = partial(Serving(stores.clickhouse, stores.identities).query, context)
    for id_, _ in levels.values():  # without them, every series would be under no node, and the errors would cancel out
        if await fva_reads.count_members(ask, id_) != members.get(id_):
            raise ProjectionMismatch(f"hierarchy version {id_}: ClickHouse does not hold its members")
    results: dict[Key, LevelResult] = {}
    series = 0
    for demand_type in run.demand_types or (None,):
        of = Compared(plan.id, plan.run_id, run.forecast_table, demand_type, span, progress, turns, levels)
        reader = _Reader(stores, context, of, snapshot.id, first, step(first, span.length, run.bucket), run.bucket)
        found = await _measure(reader, len(adjusters), fva_table.levels_of(counts), beat)
        series += found[None].counted.series
        results |= {Key(demand_type, level): one for level, one in found.items()}
    if series != plan.series:
        raise ProjectionMismatch(f"run {plan.run_id}: ClickHouse does not hold its series")
    measured = Measured(plan.id, snapshot.version, first, span.length, now)
    async with work.transaction(context) as connection:
        return await fva_table.record_results(connection, context.tenant_id, measured, adjusters, results)


@dataclass(frozen=True, slots=True)
class _Part:
    """The series of a slice: what was forecast and sold in the periods that count, and what each turn added."""

    nodes: Nodes
    added: Added
    state: npt.NDArray[np.uint8]  # of each series and period
    groups: dict[Level, tuple[Codes, Places]]  # the nodes, and the place there of that of each series


class _Reader:
    """Reads the slices of one demand type of a plan."""

    def __init__(
        self,
        stores: Stores,
        context: TenantContext,
        of: Compared,
        snapshot_id: UUID,
        first: date,
        before: date,
        bucket: Bucket,
    ) -> None:
        self.of = of
        self._stores = stores
        self._context = context
        self._ask = partial(Serving(stores.clickhouse, stores.identities).query, context)
        self._sold = partial(
            fva_reads.sold_rows, of, snapshot_id=snapshot_id, first=first, before=before, bucket=bucket
        )

    async def slices(self) -> list[Slice]:
        return await fva_reads.slices_of(self._ask, self.of)

    async def _table(self, query: tuple[str, dict[str, Value]]) -> pa.Table:
        reader = await self._stores.identities.reader(self._context.tenant_id)
        return pq.read_table(io.BytesIO(await self._stores.clickhouse.parquet(reader, *query)))

    async def read(self, part: Slice, levels: Sequence[Level | None]) -> _Part:
        """Raises ProjectionMismatch when the turns do not add up to what the plan has."""
        forecast = await self._table(fva_reads.forecast_rows(self.of, part))
        sold = await self._table(self._sold(part))
        added = await self._table(fva_reads.added_rows(self.of, part)) if self.of.turns else None
        found = await asyncio.to_thread(_joined, forecast, sold, added, self.of.span.length, levels)
        edited = await fva_reads.read_edited(self._ask, self.of, part)
        in_turns = found.added.values.sum(axis=0)
        size = float(np.abs(found.added.values).sum())
        if np.any(np.abs(in_turns - np.array(edited)) > tolerance(size, size)):
            raise ProjectionMismatch(f"plan version {self.of.version_id}: its edits do not add up to its numbers")
        return _masked(found)


def _matrix(column: pa.ChunkedArray[Any], periods: int, kind: type = np.float64) -> npt.NDArray[Any]:
    values: npt.NDArray[Any] = pc.list_flatten(column).to_numpy()
    return values.astype(kind).reshape(len(column), periods)


def _places(ids: npt.NDArray[np.uint64], wanted: pa.ChunkedArray[Any]) -> Places:
    """Where each of `wanted` is in `ids`, which are sorted and have them all."""
    asked = wanted.to_numpy()
    places = np.searchsorted(ids, asked)
    if len(asked) and (places.max(initial=0) >= len(ids) or np.any(ids[places] != asked)):
        raise ProjectionMismatch("rows of a series that the plan's run does not have")
    return places.astype(np.int64)


def _joined(
    forecast: pa.Table, sold: pa.Table, added: pa.Table | None, periods: int, levels: Sequence[Level | None]
) -> _Part:
    forecast = forecast.sort_by("series_id")
    ids = forecast["series_id"].to_numpy()
    actual = np.zeros((len(ids), periods))
    state = np.full((len(ids), periods), MISSING, dtype=np.uint8)
    if len(sold):
        places = _places(ids, sold["series_id"])
        actual[places] = _matrix(sold["sold"], periods)
        state[places] = _matrix(sold["state"], periods, np.uint8)
    turns = Added(np.empty(0, np.int64), np.empty(0, np.int64), np.empty((0, periods)))
    if added is not None and len(added):
        turn = added["turn"].to_numpy().astype(np.int64)
        turns = Added(turn, _places(ids, added["series_id"]), _matrix(added["added"], periods))
    groups = {one: _groups(forecast, one) for one in levels if one is not None}
    return _Part(Nodes(_matrix(forecast["forecast"], periods), actual), turns, state, groups)


def _groups(forecast: pa.Table, level: Level) -> tuple[Codes, Places]:
    """Numbers in the place of the codes, which are long and the same for many series."""
    name = MEMBER[level.hierarchy] if level.level == 1 else f"{level.hierarchy.value}_{level.level}"
    found = forecast[name].combine_chunks().dictionary_encode()
    return found.dictionary.to_numpy(zero_copy_only=False).astype(np.str_), found.indices.to_numpy().astype(np.int64)


def _masked(part: _Part) -> _Part:
    """Only what is known: a series without a record in a period, or short of stock, is left out of it on every side."""
    known = part.state == OBSERVED
    nodes = Nodes(part.nodes.forecast * known, part.nodes.sold * known)
    added = Added(part.added.turn, part.added.node, part.added.values * known[part.added.node])
    return _Part(nodes, added, part.state, part.groups)


async def _measure(
    reader: _Reader, adjusters: int, levels: Sequence[Level | None], beat: Beat
) -> dict[Level | None, LevelResult]:
    periods = reader.of.span.length
    turns = [turn.adjuster for turn in reader.of.turns]
    tallies = {level: Tally(adjusters, periods) for level in levels}
    states = np.zeros((3, periods), dtype=np.int64)
    slices = await reader.slices()
    with tempfile.TemporaryDirectory(prefix="horizon-fva-") as folder:
        spill = _Spill(Path(folder), parts=1 + len(slices) * fva_reads.SERIES // NODES_AT_ONCE)
        for place, one in enumerate(slices):
            part = await reader.read(one, levels)
            for state in (MISSING, OBSERVED, CENSORED):
                states[state] += (part.state == state).sum(axis=0)
            await asyncio.to_thread(_add_slice, part, tallies, turns, spill, place, whole_items=one.parts == 1)
            beat()
        for level in levels:
            if level is not None:
                await asyncio.to_thread(spill.add_up, level, tallies[level], turns)
                beat()
    by_state = [tuple(int(one) for one in states[state]) for state in (OBSERVED, MISSING, CENSORED)]
    return {level: tally.result(Counted(*by_state)) for level, tally in tallies.items()}


def _add_slice(
    part: _Part,
    tallies: Mapping[Level | None, Tally],
    turns: Sequence[int],
    spill: _Spill,
    place: int,
    *,
    whole_items: bool,
) -> None:
    for level, tally in tallies.items():
        if level is None:
            tally.add(part.nodes, part.added, turns=turns)
            continue
        codes, groups = part.groups[level]
        nodes, added = grouped(part.nodes, part.added, groups, len(codes))
        if whole_items and level == ITEMS:  # a slice is a range of items: no other has series of these
            tally.add(nodes, added, turns=turns)
        else:
            spill.put(level, place, codes, nodes, added)


class _Spill:
    """What each slice has of the nodes of a level, on disk, in `parts` by a hash of the node."""

    def __init__(self, folder: Path, parts: int) -> None:
        self._folder = folder
        self._parts = parts

    def _files(self, level: Level, part: int) -> str:
        return f"{level.hierarchy.value}-{level.level}-{part}-"

    def put(self, level: Level, place: int, codes: Codes, nodes: Nodes, added: Added) -> None:
        of = np.array([zlib.crc32(code.encode()) % self._parts for code in codes.tolist()], dtype=np.int64)
        for part in np.unique(of).tolist():
            kept = np.flatnonzero(of == part)
            rows = np.flatnonzero(of[added.node] == part)
            np.savez(
                self._folder / f"{self._files(level, part)}{place}.npz",
                codes=codes[kept],
                forecast=nodes.forecast[kept],
                sold=nodes.sold[kept],
                turn=added.turn[rows],
                node=np.searchsorted(kept, added.node[rows]),
                added=added.values[rows],
            )

    def add_up(self, level: Level, tally: Tally, turns: Sequence[int]) -> None:
        for part in range(self._parts):
            files = sorted(self._folder.glob(f"{self._files(level, part)}*.npz"))
            if not files:
                continue
            held = [dict(np.load(file)) for file in files]
            codes, groups = np.unique(np.concatenate([one["codes"] for one in held]), return_inverse=True)
            before = np.cumsum([0, *(len(one["codes"]) for one in held[:-1])])
            nodes = Nodes(*(np.concatenate([one[name] for one in held]) for name in ("forecast", "sold")))
            node = np.concatenate([one["node"] + skipped for one, skipped in zip(held, before, strict=True)])
            turn, values = (np.concatenate([one[name] for one in held]) for name in ("turn", "added"))
            added = Added(turn, node, values)
            tally.add(*grouped(nodes, added, groups, len(codes)), turns=turns)
            for file in files:
                file.unlink()
