"""Demand snapshots: immutable versions of a tenant's demand history at one grain (02-data-platform §2, §3).

A batch replaces its window: between its first and its last period, its rows take the place of every earlier
row of that grain; outside it, earlier rows stay. A snapshot is a list of files, one month per file or more, so
the months a batch does not touch are the files of the snapshot before it. Only the window's first and last
month can hold rows from both, so only they are read again, however long the history is.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import DEMAND_HISTORY, Grain
from horizon.core.lake_files import LakeFile

assert DEMAND_HISTORY.fact is not None
PERIOD = DEMAND_HISTORY.fact.period
KEYS = DEMAND_HISTORY.fact.keys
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
    file: LakeFile
    batch_ids: tuple[UUID, ...]


@dataclass(frozen=True, slots=True)
class DemandSnapshot:
    """One version of the demand history at `grain`, never modified. Its data quality report is the one of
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
class BaseFiles:
    """What becomes of the files of the snapshot before: the window leaves them, mixes them or replaces them."""

    shared: tuple[SnapshotFile, ...]
    mixed: tuple[SnapshotFile, ...]  # in the window's first or last month: to read, for the rows outside it
    replaced: tuple[SnapshotFile, ...]


def month_of(day: date) -> date:
    return day.replace(day=1)


def window_of(table: pa.Table) -> Window | None:
    if table.num_rows == 0:
        return None
    period = table.column(PERIOD)
    return Window(pc.min(period).as_py(), pc.max(period).as_py())


def months_of(table: pa.Table) -> set[date]:
    return {month_of(day) for day in pc.unique(table.column(PERIOD)).to_pylist() if day is not None}


def split_base(files: Sequence[SnapshotFile], window: Window | None) -> BaseFiles:
    if window is None:
        return BaseFiles(tuple(files), (), ())
    first, last = month_of(window.first), month_of(window.last)
    return BaseFiles(
        shared=tuple(f for f in files if not first <= f.month <= last),
        mixed=tuple(f for f in files if f.month in (first, last)),
        replaced=tuple(f for f in files if first < f.month < last),
    )


def outside(table: pa.Table, window: Window) -> pa.Table:
    """The rows the window does not replace."""
    period = table.column(PERIOD)
    return table.filter(
        pc.or_(
            pc.less(period, pa.scalar(window.first, pa.date32())),
            pc.greater(period, pa.scalar(window.last, pa.date32())),
        )
    )


def by_month(table: pa.Table) -> list[tuple[date, pa.Table]]:
    """The rows of each month present, months in order. Within a month, each series' rows are together and in
    time order: readers of one item skip row groups, and equal neighbours compress well."""
    if table.num_rows == 0:
        return []
    month = pc.cast(pc.floor_temporal(table.column(PERIOD), unit="month"), pa.date32())
    order = pc.sort_indices(
        table.select([*KEYS, PERIOD]).append_column(_MONTH, month),
        sort_keys=[(name, "ascending") for name in (_MONTH, *KEYS, PERIOD)],
    )
    ordered = table.take(order)
    # One pass, however many months: where each month ends in the sorted rows.
    ends = pc.run_end_encode(month.take(order).combine_chunks())  # type: ignore[attr-defined]  # not in the stubs
    parts, start = [], 0
    for value, end in zip(ends.values.to_pylist(), ends.run_ends.to_pylist(), strict=True):
        parts.append((value, ordered.slice(start, end - start)))
        start = end
    return parts
