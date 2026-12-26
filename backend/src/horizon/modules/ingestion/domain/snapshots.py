"""Snapshots: immutable versions of one fact dataset of a tenant at one grain, demand history or inventory
(02-data-platform §2.4, §2.5).

A batch replaces its window: between its first and its last period, its rows take the place of every earlier
row of that grain; outside it, earlier rows stay. A snapshot is a list of files, each with rows of one month.
A merge touches only the months of the window, and lists the files of the others as they are.

A month that fits one part is kept as one file. A larger one is not: rewriting it for each day a tenant sends
would cost the whole month in time and memory. There the batch adds its own files, and of the files before it
only those with rows on both sides of a window's edge are rewritten, one at a time. A period's rows all come
from one batch, so such a month has at most one group of files per period.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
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
    month = pc.cast(pc.floor_temporal(table.column(fact.period), unit="month"), pa.date32())
    order = pc.sort_indices(
        table.select([*fact.keys, fact.period]).append_column(_MONTH, month),
        sort_keys=[(name, "ascending") for name in (_MONTH, *fact.keys, fact.period)],
    )
    ordered = table.take(order)
    # One pass, however many months: where each month ends in the sorted rows.
    ends = pc.run_end_encode(month.take(order).combine_chunks())  # type: ignore[attr-defined]  # not in the stubs
    parts, start = [], 0
    for value, end in zip(ends.values.to_pylist(), ends.run_ends.to_pylist(), strict=True):
        parts.append((value, ordered.slice(start, end - start)))
        start = end
    return parts
