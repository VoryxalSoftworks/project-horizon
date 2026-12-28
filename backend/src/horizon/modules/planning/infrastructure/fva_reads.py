"""What the comparison of a frozen plan with what was sold reads of the serving store (issue #32, 02-data-platform
§4.3), as the tenant's reader: a slice of the series at a time, one row per series and one per series and turn of
edits, so that no query meets the reader's limits however large the plan is. As for an edit, no other identity will do:
the tenant's batch user only writes (ADR-0025). The SQL is put together from fixed pieces."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from horizon.core.clickhouse import Value
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.edits import Progress, Span
from horizon.modules.planning.domain.fva import Turn
from horizon.modules.planning.domain.grid import Bucket, Hierarchy
from horizon.modules.planning.infrastructure.edit_reads import Ask, Slice, cut_run
from horizon.modules.planning.infrastructure.grid_reads import Applied, added_parts
from horizon.modules.planning.infrastructure.lock_reads import MEMBER

SERIES = 100_000  # of a slice, about: with 28 periods, a few tens of MB in the worker
ROWS = 900_000  # of an answer: the reader gives 1,000,000
MISSING, OBSERVED, CENSORED = 0, 1, 2

Fetch = Callable[[str, Mapping[str, Value]], Awaitable[bytes]]  # the rows of a query as Parquet, as the tenant's reader


@dataclass(frozen=True, slots=True)
class Compared:
    """The numbers of a plan version to compare: of one demand type, in the periods that count."""

    version_id: UUID
    run_id: UUID
    forecast_table: str
    demand_type: DemandType | None
    span: Span
    progress: Progress  # of the version's edits, which have all ended
    turns: Sequence[Turn]
    levels: Mapping[Hierarchy, tuple[UUID, int]]  # the hierarchy versions with nodes, and how many levels each has

    def where(self, part: Slice | None, params: dict[str, Value]) -> str:
        """Which series, after a condition."""
        of_type = ""
        if self.demand_type is not None:
            of_type = " AND demand_type = {demand_type:String}"
            params["demand_type"] = self.demand_type.value
        return of_type + ("" if part is None else part.where(params))

    def shown(self, values: str, params: dict[str, Value]) -> str:
        params |= {"first": self.span.skipped + 1, "length": self.span.length}
        return f"arraySlice({values}, {{first:UInt32}}, {{length:UInt32}})"


async def slices_of(ask: Ask, of: Compared) -> list[Slice]:
    """Each series of the run is in one, and the rows of its turns fit one answer."""
    params: dict[str, Value] = {}
    found = []
    for part in await cut_run(ask, of.run_id, of.forecast_table, SERIES, of.where(None, params), params):
        rows = await _turn_rows(ask, of, part)
        cuts = -(-rows // ROWS) or 1
        found += [Slice(part.first, part.last, part.part + part.parts * cut, part.parts * cuts) for cut in range(cuts)]
    return found


async def count_members(ask: Ask, version_id: UUID) -> int:
    """How many members of a hierarchy version are there to join."""
    sql = "SELECT count() AS n FROM hierarchy_members WHERE hierarchy_version_id = {version:UUID}"
    (row,) = await ask(sql, {"version": version_id})
    return int(str(row["n"]))


async def _turn_rows(ask: Ask, of: Compared, part: Slice) -> int:
    if not of.turns:
        return 0
    params: dict[str, Value] = {"version": of.version_id, "seqs": _seqs(of)}
    where = of.where(part, params)
    (row,) = await ask(
        "SELECT count() AS n FROM plan_edits_all WHERE plan_version_id = {version:UUID} "  # noqa: S608 - fixed pieces
        f"AND seq IN {{seqs:Array(UInt32)}}{where}",
        params,
    )
    return int(str(row["n"]))


def _seqs(of: Compared) -> list[int]:
    return [seq for turn in of.turns for seq in turn.seqs]


def forecast_rows(of: Compared, part: Slice) -> tuple[str, dict[str, Value]]:
    """The series of the slice: their codes, the nodes they are under in each hierarchy, from level 2 up, and what was
    forecast in the periods that count. A code outside its hierarchy is under no node: ''."""
    params: dict[str, Value] = {"run": of.run_id}
    where = of.where(part, params)
    values = of.shown("sumForEach(forecast)", params)
    codes = ", ".join(MEMBER.values())
    nodes, joins = "", ""
    for hierarchy, (version_id, levels) in of.levels.items():
        name, member = hierarchy.value, MEMBER[hierarchy]
        params[f"{name}_version"] = version_id
        only = " AND member_code >= {slice_first:String} AND member_code <= {slice_last:String}"
        nodes += "".join(f", {name}.nodes[{place}] AS {name}_{place + 1}" for place in range(1, levels))
        joins += (
            f" ANY LEFT JOIN (SELECT member_code, nodes FROM hierarchy_members "  # noqa: S608 - fixed pieces
            f"WHERE hierarchy_version_id = {{{name}_version:UUID}}{only if hierarchy is Hierarchy.PRODUCT else ''}"
            f") AS {name} ON {name}.member_code = s.{member}"
        )
    sql = (
        f"SELECT s.series_id AS series_id, {', '.join(f's.{one} AS {one}' for one in MEMBER.values())}, "  # noqa: S608
        f"s.forecast AS forecast{nodes} FROM (SELECT series_id, {codes}, {values} AS forecast "
        f"FROM {of.forecast_table} WHERE run_id = {{run:UUID}}{where} GROUP BY series_id, {codes}) AS s{joins}"
    )
    return sql, params


def sold_rows(
    of: Compared, part: Slice, snapshot_id: UUID, first: date, before: date, bucket: Bucket
) -> tuple[str, dict[str, Value]]:
    """What the series of the slice that have a record sold, and the state of each period, from `first`, the first
    period that counts, to before `before`."""
    places = {
        Bucket.DAY: "dateDiff('day', {since:Date}, period_start)",
        Bucket.WEEK: "intDiv(dateDiff('day', {since:Date}, period_start), 7)",
        Bucket.MONTH: "dateDiff('month', {since:Date}, period_start)",
    }
    params: dict[str, Value] = {"run": of.run_id, "snapshot": snapshot_id, "since": first, "before": before}
    where = of.where(part, params)
    place, length = f"toUInt32({places[bucket]})", int(of.span.length)
    state = (
        f"multiIf(quantity IS NULL, {MISSING}, observation_state = 'observed', {OBSERVED}, "
        f"observation_state = 'censored', {CENSORED}, {MISSING})"
    )
    sql = (
        f"SELECT series_id, groupArrayInsertAt(0., {length})(ifNull(quantity, 0.), {place}) AS sold, "  # noqa: S608
        f"groupArrayInsertAt(toUInt8({MISSING}), {length})(toUInt8({state}), {place}) AS state FROM demand_history "
        "WHERE source IN (SELECT source FROM snapshot_files WHERE snapshot_id = {snapshot:UUID}) "
        "AND period_start >= {since:Date} AND period_start < {before:Date} "
        f"AND series_id IN (SELECT series_id FROM {of.forecast_table} WHERE run_id = {{run:UUID}}{where}) "
        "GROUP BY series_id"
    )
    return sql, params


def added_rows(of: Compared, part: Slice) -> tuple[str, dict[str, Value]]:
    """What each turn, by its place, added to each series of the slice."""
    params: dict[str, Value] = {
        "version": of.version_id,
        "seqs": _seqs(of),
        "places": [place for place, turn in enumerate(of.turns) for _ in turn.seqs],
    }
    where = of.where(part, params)
    sql = (
        "SELECT series_id, transform(seq, {seqs:Array(UInt32)}, {places:Array(UInt32)}, toUInt32(0)) AS turn, "  # noqa: S608
        f"{of.shown('sumForEach(added)', params)} AS added FROM plan_edits_all "
        f"WHERE plan_version_id = {{version:UUID}} AND seq IN {{seqs:Array(UInt32)}}{where} GROUP BY series_id, turn"
    )
    return sql, params


async def read_edited(ask: Ask, of: Compared, part: Slice) -> list[float]:
    """What all of the plan's edits add in the slice, by period, as the grid reads them: what `added_rows` has to add
    up to."""
    params: dict[str, Value] = {}
    where = of.where(part, params)
    shown = of.shown("added", params)
    rows = " UNION ALL ".join(
        f"SELECT {shown} AS added FROM {table} WHERE {of_version}{where}"  # noqa: S608 - fixed pieces
        for table, of_version in added_parts(Applied(of.version_id, of.progress), params)
    )
    (row,) = await ask(f"SELECT sumForEach(added) AS total FROM ({rows})", params)  # noqa: S608
    total = row["total"]
    assert isinstance(total, list)
    return [float(one) for one in total] or [0.0] * of.span.length
