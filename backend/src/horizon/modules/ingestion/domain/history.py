"""The rules that need what the tenant already has (02-data-platform §2.2): codes its master data lacks, and a
batch that differs from the committed batches before it.

A committed batch is remembered as a `BatchProfile`, a few numbers, so checking a batch never reads earlier
rows. The history the comparisons see is rebuilt from the profiles with the snapshot's window replace (§2.4):
a batch takes the place of every earlier period between its first and its last.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from statistics import fmean, median, pstdev
from typing import Any, cast

import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import Bucket, DatasetContract

VOLUME_BATCHES = 8  # the trailing batches whose median row count a batch is compared with
VOLUME_FLOOR = 0.4  # of that median: below it, the batch is more than 60 % smaller
SHIFT_PERIODS = 12  # the periods before one that give its mean and sigma
SHIFT_MIN_PERIODS = 4  # fewer say nothing about what is normal
SHIFT_SIGMAS = 5.0
STALE_PERIODS = 2  # buckets without new data before it is stale
MEASURES = {"demand_history": "quantity", "inventory_snapshot": "on_hand"}  # what a period's total adds up


@dataclass(frozen=True, slots=True)
class BatchProfile:
    """What later batches are compared with. `totals` has the periods with at least one value: a period that is
    only missing has none, never zero. `first_rows` locates each period in the batch being checked and is not
    stored."""

    rows: int
    first_period: date | None
    last_period: date | None
    totals: Mapping[date, float]
    first_rows: Mapping[date, int] = field(default_factory=dict, compare=False)


def profile(table: pa.Table, contract: DatasetContract) -> BatchProfile:
    if contract.fact is None or table.num_rows == 0:
        return BatchProfile(table.num_rows, None, None, {})
    return profile_of(table.num_rows, period_sums(table, contract))


def period_sums(table: pa.Table, contract: DatasetContract) -> dict[date, tuple[float | None, int]]:
    """The total of each period of a fact table, None without any value, and the period's first row."""
    assert contract.fact is not None
    grouped = (
        pa.table(
            {
                "period": table.column(contract.fact.period),
                "value": table.column(MEASURES[contract.name]),
                "row": pa.array(range(table.num_rows), pa.int64()),
            }
        )
        .group_by("period")
        .aggregate([("value", "sum"), ("row", "min")])
    )
    periods = cast(list[date], grouped.column("period").to_pylist())
    values: list[float | None] = grouped.column("value_sum").to_pylist()
    rows = cast(list[int], grouped.column("row_min").to_pylist())
    return dict(zip(periods, zip(values, rows, strict=True), strict=True))


def profile_of(rows: int, sums: Mapping[date, tuple[float | None, int]]) -> BatchProfile:
    periods = sorted(sums)
    return BatchProfile(
        rows,
        periods[0],
        periods[-1],
        # A quantity that is not a finite number blocks the batch, and the database cannot store it.
        {day: value for day in periods if (value := sums[day][0]) is not None and math.isfinite(value)},
        {day: sums[day][1] for day in periods},
    )


def unknown_rows(column: Any, known: pa.StringArray) -> Any:  # noqa: ANN401 - pyarrow arrays
    """A mask of the rows whose code master data does not have. A row without a code is another rule's."""
    return pc.and_(pc.is_valid(column), pc.invert(pc.is_in(column, value_set=known)))


def is_small(rows: int, earlier: Sequence[BatchProfile]) -> bool:
    """Whether a batch of `rows` is far below the trailing median. `earlier` is the oldest first."""
    return bool(earlier) and rows < VOLUME_FLOOR * median(before.rows for before in earlier[-VOLUME_BATCHES:])


def shifted_periods(current: BatchProfile, earlier: Sequence[BatchProfile], bucket: Bucket) -> list[date]:
    """The batch's periods whose total is outside `SHIFT_SIGMAS` of the `SHIFT_PERIODS` buckets before them."""
    history = {bucket_number(day, bucket): total for day, total in _history(earlier).items()}
    shifted: list[date] = []
    for period, total in sorted(current.totals.items()):
        number = bucket_number(period, bucket)
        before = [history[n] for n in range(number - SHIFT_PERIODS, number) if n in history]
        if len(before) < SHIFT_MIN_PERIODS:
            continue
        mean = fmean(before)
        # The second term is for equal totals, whose sum and mean may differ in the last bits.
        allowed = max(SHIFT_SIGMAS * pstdev(before), 1e-9 * max(1.0, abs(mean)))
        if abs(total - mean) > allowed:
            shifted.append(period)
    return shifted


def stale_periods(current: BatchProfile, earlier: Sequence[BatchProfile], bucket: Bucket, today: date) -> int | None:
    """How many buckets behind `today` the newest data is, when that is stale. A first batch is never."""
    before = [known.last_period for known in earlier if known.last_period is not None]
    if not before or current.last_period is None:
        return None
    behind = bucket_number(today, bucket) - bucket_number(max(*before, current.last_period), bucket)
    return behind if behind >= STALE_PERIODS else None


def history_start(first: date, bucket: Bucket) -> date:
    """The earliest day a batch starting at `first` can be compared with: `SHIFT_PERIODS` buckets before."""
    number = bucket_number(first, bucket) - SHIFT_PERIODS
    if bucket == "month":
        number = max(number, 12)  # January of year 1: an ERP's empty date is near it
        return date(number // 12, number % 12 + 1, 1)
    return date.fromordinal(max(1, number if bucket == "day" else number * 7 + 1))


def superseded(newest_first: Sequence[tuple[date, date]], *, since: date) -> list[bool]:
    """For each batch's window of periods, whether newer batches replaced all of it from `since` on. Its totals
    are then not part of the history, so they need not be read: a tenant that sends its whole history every day
    costs one batch, not all of them."""
    covered: list[tuple[date, date]] = []  # disjoint
    result: list[bool] = []
    for first, last in newest_first:
        start = max(first, since)
        result.append(start > last or any(low <= start and last <= high for low, high in covered))
        touching = [(low, high) for low, high in covered if low <= last and first <= high]
        covered = [window for window in covered if window not in touching]
        covered.append((min([first, *(low for low, _ in touching)]), max([last, *(high for _, high in touching)])))
    return result


def _history(earlier: Sequence[BatchProfile]) -> dict[date, float]:
    history: dict[date, float] = {}
    for batch in earlier:
        first, last = batch.first_period, batch.last_period
        if first is None or last is None:
            continue
        history = {day: total for day, total in history.items() if not first <= day <= last}
        history.update(batch.totals)
    return history


def bucket_number(day: date, bucket: Bucket) -> int:
    """Consecutive numbers for consecutive buckets; weeks start on a Monday."""
    if bucket == "month":
        return day.year * 12 + day.month - 1
    if bucket == "day":
        return day.toordinal()
    return (day.toordinal() - 1) // 7  # ordinal 1 is a Monday
