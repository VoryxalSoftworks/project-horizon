"""Snapshots: immutable versions of one fact dataset of a tenant at one grain, demand history or inventory
(02-data-platform §2.4, §2.5).

A batch replaces its window: between its first and its last period, its rows take the place of every earlier
row of that grain; outside it, earlier rows stay. A Bridge Agent's batch declares its window, which may be
wider than its rows: a period that lost all its rows in the source is then emptied (#507). A snapshot is a list of
files, each with rows of one month. A merge touches only the months of the window, and lists the files of the others
as they are.

A month that fits one part is kept as one file. A larger one is not: rewriting it for each day a tenant sends
would cost the whole month in time and memory. There the batch adds its own files, and of the files before it
only those with rows on both sides of a window's edge are rewritten, one at a time. A period's rows all come
from one batch, so such a month has at most one group of files per period.
"""

from __future__ import annotations

import random
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import FactShape, Grain
from horizon.core.lake_files import LakeFile

_MONTH = "__month"


@dataclass(frozen=True, slots=True)
class Window:
    """The periods a batch covers, both ends included."""

    first: date
    last: date


@dataclass(frozen=True, slots=True)
class SnapshotFile:
    """Rows of one calendar month. `batch_ids` are the batches whose rows the file may hold."""

    month: date
    periods: Window  # of its first and last row
    file: LakeFile
    batch_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class Snapshot:
    """One version of a fact dataset at `grain`, never modified. Its data quality report is the one of
    `batch_id`, the batch that made it."""

    id: UUID
    grain: Grain
    version: int  # 1, 2, 3, … within the grain
    batch_id: UUID
    base_id: UUID | None  # the version before it
    window: Window | None  # None for a batch without rows
    rows: int
    rows_replaced: int  # rows of the base that the window took out
    contract_version: int
    created_at: datetime
    files: tuple[SnapshotFile, ...]  # by month

    @property
    def source_batches(self) -> tuple[UUID, ...]:
        """Every batch whose rows the snapshot may hold, the oldest first."""
        return tuple(sorted({batch_id for file in self.files for batch_id in file.batch_ids}))


@dataclass(frozen=True, slots=True)
class DemandSnapshot(Snapshot):
    """One version of the demand history. A type of its own, so that no run takes stock for demand."""


@dataclass(frozen=True, slots=True)
class InventorySnapshot(Snapshot):
    """One version of the stock balances."""


@dataclass(frozen=True, slots=True)
class SnapshotVersion:
    """A snapshot without its files, for who decides what to keep of it."""

    id: UUID
    grain: Grain
    version: int
    created_at: datetime


@dataclass(frozen=True, slots=True)
class DatedVersion(SnapshotVersion):
    """A snapshot without its files, for who chooses one."""

    periods: Window | None  # of its first and last row, from any batch; None for a snapshot without rows


@dataclass(frozen=True, slots=True)
class Merged:
    """A batch merged into the months of its window. It holds for every base whose files in the window's first
    and last month are `edges`: nothing else of the base was read."""

    window: Window | None
    batch_rows: int
    edges: tuple[SnapshotFile, ...]
    files: tuple[SnapshotFile, ...]  # every file of the window's months

    def fits(self, base: Sequence[SnapshotFile]) -> bool:
        return edges_of(base, self.window) == self.edges

    def onto(self, base: Sequence[SnapshotFile]) -> tuple[tuple[SnapshotFile, ...], int]:
        """The files of the new snapshot, and how many rows of `base` it replaces."""
        others = tuple(file for file in base if not _touches(file, self.window))
        kept = rows_in(self.files) - self.batch_rows
        files = sorted((*others, *self.files), key=lambda file: (file.month, file.periods.first, file.file.key))
        return tuple(files), rows_in(base) - rows_in(others) - kept


def newest_of_each_grain(versions: Iterable[SnapshotVersion]) -> list[SnapshotVersion]:
    return list({one.grain: one for one in sorted(versions, key=lambda one: one.version)}.values())


def rows_in(files: Iterable[SnapshotFile]) -> int:
    return sum(file.file.rows for file in files)


def month_of(day: date) -> date:
    return day.replace(day=1)


def window_of(table: pa.Table, fact: FactShape) -> Window | None:
    if table.num_rows == 0:
        return None
    period = table.column(fact.period)
    return Window(pc.min(period).as_py(), pc.max(period).as_py())


def _touches(file: SnapshotFile, window: Window | None) -> bool:
    return window is not None and month_of(window.first) <= file.month <= month_of(window.last)


def edges_of(files: Sequence[SnapshotFile], window: Window | None) -> tuple[SnapshotFile, ...]:
    """The files of the window's first and last month, the only ones that can have rows outside it."""
    if window is None:
        return ()
    return tuple(file for file in files if file.month in (month_of(window.first), month_of(window.last)))


def is_outside(periods: Window, window: Window) -> bool:
    return periods.last < window.first or periods.first > window.last


def is_inside(periods: Window, window: Window) -> bool:
    return window.first <= periods.first and periods.last <= window.last


def outside(table: pa.Table, window: Window, fact: FactShape) -> pa.Table:
    """The rows the window does not replace."""
    period = table.column(fact.period)
    return table.filter(
        pc.or_(
            pc.less(period, pa.scalar(window.first, pa.date32())),
            pc.greater(period, pa.scalar(window.last, pa.date32())),
        )
    )


def by_month(table: pa.Table, fact: FactShape) -> list[tuple[date, pa.Table]]:
    """The rows of each month present, months in order. Within a month, each series' rows are together and in
    time order: readers of one item skip row groups, and equal neighbours compress well."""
    if table.num_rows == 0:
        return []
    month = _month_column(table, fact)
    order = pc.sort_indices(
        table.select([*fact.keys, fact.period]).append_column(_MONTH, month),
        sort_keys=[(name, "ascending") for name in (_MONTH, *fact.keys, fact.period)],
    )
    ordered = table.take(order)
    # One pass, however many months: where each month ends in the sorted rows.
    ends = pc.run_end_encode(month.take(order))  # type: ignore[attr-defined]  # not in the stubs
    parts, start = [], 0
    for value, end in zip(ends.values.to_pylist(), ends.run_ends.to_pylist(), strict=True):
        parts.append((value, ordered.slice(start, end - start)))
        start = end
    return parts


_SAMPLES = 400_000  # rows of a batch, about, that say where to cut its large months
_CUT = "__cut"


class PieceCutter:
    """Where to cut a batch too large to hold into pieces of about `part_rows` rows, each a range of months or, within a
    month larger than that, of series: the order of `by_month`. `count` every table of the batch, `cut`, then ask for
    the `pieces` of each table again.

    The cuts come from a sample: one row at random of every `step`, so that no order of the rows makes a piece much
    larger than the others."""

    def __init__(self, fact: FactShape, part_rows: int, rows: int) -> None:
        self._step = max(1, rows // _SAMPLES)
        self._fact = fact
        self._order = [*fact.keys, fact.period]
        self._part_rows = part_rows
        self._samples: list[pa.Table] = []
        self._first: dict[date, int] = {}  # the first piece of each month
        self._cuts: dict[date, pa.Table] = {}  # of a month in several pieces: the first row of each but the first
        self.months: dict[date, int] = {}
        self.window: Window | None = None

    def count(self, table: pa.Table) -> None:
        window = window_of(table, self._fact)
        if window is None:
            return
        self.window = Window(
            min(window.first, self.window.first if self.window else window.first),
            max(window.last, self.window.last if self.window else window.last),
        )
        month = _month_column(table, self._fact)
        counted = pc.value_counts(month)
        for found, rows in zip(counted.field("values").to_pylist(), counted.field("counts").to_pylist(), strict=True):
            self.months[found] = self.months.get(found, 0) + rows
        chosen = pa.array(
            [
                random.randrange(start, min(start + self._step, table.num_rows))  # noqa: S311 - a sample, not a secret
                for start in range(0, table.num_rows, self._step)
            ],
            pa.int64(),
        )
        self._samples.append(table.select(self._order).take(chosen).append_column(_MONTH, month.take(chosen)))

    def cut(self) -> None:
        self.months = dict(sorted(self.months.items()))
        samples = pa.concat_tables(self._samples) if self._samples else None
        self._samples = []
        piece, filled = 0, 0
        for month, rows in self.months.items():
            if filled and filled + rows > self._part_rows:
                piece, filled = piece + 1, 0
            self._first[month] = piece
            filled += rows
            if rows > self._part_rows:
                assert samples is not None
                self._cuts[month] = self._cuts_of(samples, month, rows)
                piece, filled = piece + self._cuts[month].num_rows + 1, 0

    def is_cut(self, month: date) -> bool:
        return month in self._cuts

    def pieces(self, table: pa.Table) -> Any:  # noqa: ANN401 - a pyarrow int64 array
        """The piece of each row."""
        month = _month_column(table, self._fact)
        names = pa.array(list(self._first), pa.date32())
        pieces: Any = pc.take(pa.array(list(self._first.values()), pa.int64()), pc.index_in(month, value_set=names))
        for one, cuts in self._cuts.items():
            here = pc.equal(month, pa.scalar(one, pa.date32()))
            if pc.any(here).as_py():
                after = self._cuts_before(table.select(self._order).filter(here), cuts)
                pieces = pc.replace_with_mask(pieces, here, pc.add(after, pa.scalar(self._first[one], pa.int64())))
        return pieces

    def _cuts_of(self, samples: pa.Table, month: date, rows: int) -> pa.Table:
        found = samples.filter(pc.equal(samples.column(_MONTH), pa.scalar(month, pa.date32())))
        found = found.sort_by([(name, "ascending") for name in self._order])
        count = -(-rows * 10 // (self._part_rows * 9))  # a little below `part_rows` each: a sample is not exact
        places = sorted({found.num_rows * n // count for n in range(1, count)} if found.num_rows else ())
        return found.select(self._order).take(pa.array(places, pa.int64())).combine_chunks()

    def _cuts_before(self, rows: pa.Table, cuts: pa.Table) -> Any:  # noqa: ANN401 - a pyarrow int64 array
        """How many cuts come at or before each row, in the order of `by_month`."""
        both = pa.concat_tables(
            [
                cuts.append_column(_CUT, pa.repeat(pa.scalar(1, pa.int64()), cuts.num_rows)),
                rows.append_column(_CUT, pa.repeat(pa.scalar(0, pa.int64()), rows.num_rows)),
            ]
        ).combine_chunks()
        order = pc.sort_indices(both, sort_keys=[*((name, "ascending") for name in self._order), (_CUT, "descending")])
        passed = pc.cumulative_sum(both.column(_CUT).combine_chunks().take(order))
        back = pc.sort_indices(order)  # the inverse of the order
        return pc.take(passed, back).slice(cuts.num_rows)


def _month_column(table: pa.Table, fact: FactShape) -> Any:  # noqa: ANN401 - a pyarrow date32 array
    month: Any = pc.cast(pc.floor_temporal(table.column(fact.period), unit="month"), pa.date32())
    return month.combine_chunks()
