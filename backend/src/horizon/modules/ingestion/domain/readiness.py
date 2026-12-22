"""The data readiness score (02-data-platform §2.6): a few numbers about a demand snapshot, and the score
from 0 to 100 over them.

The numbers are collected one file at a time, and only one line per series is held between files, so the
memory follows the number of series and not the length of the history. The score itself is computed when it
is read, because freshness depends on the day.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import DEMAND_HISTORY, Bucket, Grain
from horizon.modules.ingestion.domain.history import bucket_number

assert DEMAND_HISTORY.fact is not None
FACT = DEMAND_HISTORY.fact  # readiness scores demand history, never stock

WEIGHTS = {"history_length": 30, "coverage": 25, "gaps": 25, "freshness": 20}
TARGET_PERIODS: dict[Bucket, int] = {"day": 730, "week": 104, "month": 24}  # two years
GAP_PENALTY = 5.0  # a fifth of the periods missing leaves nothing
STALE_AFTER = 3  # buckets over which freshness falls to nothing, after the first


@dataclass(frozen=True, slots=True)
class ReadinessStats:
    """`periods` and `missing` count each series between its first and last row, as the quality report does.
    `active_items` are those of the master data when the snapshot was profiled."""

    first_period: date | None
    last_period: date | None
    series: int
    periods: int
    missing: int
    items_with_history: int  # active items with at least one recorded period
    active_items: int


@dataclass(frozen=True, slots=True)
class Part:
    name: str
    weight: int
    value: float | None  # 0 to 1; None when it cannot be measured, and then the others share its weight


@dataclass(frozen=True, slots=True)
class Readiness:
    score: int | None
    parts: tuple[Part, ...]


class SnapshotProfiler:
    """Give `add` each file of a snapshot, then `finish`."""

    def __init__(self, grain: Grain) -> None:
        self._bucket = grain.bucket
        self._keys = [key for key in FACT.keys if key in grain.keys]
        self._series: pa.Table | None = None  # per series: first and last bucket, and recorded periods

    @property
    def rows_held(self) -> int:
        return 0 if self._series is None else self._series.num_rows

    def add(self, table: pa.Table) -> None:
        if table.num_rows == 0:
            return
        index = _bucket_numbers(table.column(FACT.period), self._bucket)
        recorded = pc.cast(pc.not_equal(table.column("observation_state"), pa.scalar("missing")), pa.int64())
        part = table.select(self._keys)
        part = part.append_column("first", index).append_column("last", index).append_column("recorded", recorded)
        held = part if self._series is None else pa.concat_tables([self._series, part.cast(self._series.schema)])
        grouped = held.group_by(self._keys).aggregate([("first", "min"), ("last", "max"), ("recorded", "sum")])
        columns = {name: grouped.column(name) for name in self._keys}
        columns |= {
            "first": grouped.column("first_min"),
            "last": grouped.column("last_max"),
            "recorded": grouped.column("recorded_sum"),
        }
        self._series = pa.table(columns).combine_chunks()

    def finish(self, active_items: pa.StringArray) -> ReadinessStats:
        series = self._series
        if series is None:
            return ReadinessStats(None, None, 0, 0, 0, 0, len(active_items))
        span = pc.add(pc.subtract(series.column("last"), series.column("first")), pa.scalar(1))
        periods = int(pc.sum(span).as_py() or 0)
        recorded = int(pc.sum(series.column("recorded")).as_py() or 0)
        items = pc.unique(series.filter(pc.greater(series.column("recorded"), pa.scalar(0))).column("item_code"))
        return ReadinessStats(
            first_period=_bucket_start(pc.min(series.column("first")).as_py(), self._bucket),
            last_period=_bucket_start(pc.max(series.column("last")).as_py(), self._bucket),
            series=series.num_rows,
            periods=periods,
            missing=periods - recorded,
            items_with_history=len(items.filter(pc.is_in(items, value_set=active_items))),
            active_items=len(active_items),
        )


def score(stats: ReadinessStats, bucket: Bucket, today: date) -> Readiness:
    values: dict[str, float | None] = dict.fromkeys(WEIGHTS)
    if stats.first_period is not None and stats.last_period is not None and stats.periods:
        span = bucket_number(stats.last_period, bucket) - bucket_number(stats.first_period, bucket) + 1
        behind = bucket_number(today, bucket) - bucket_number(stats.last_period, bucket)
        values["history_length"] = min(1.0, span / TARGET_PERIODS[bucket])
        values["coverage"] = stats.items_with_history / stats.active_items if stats.active_items else None
        values["gaps"] = max(0.0, 1.0 - GAP_PENALTY * stats.missing / stats.periods)
        values["freshness"] = min(1.0, max(0.0, 1.0 - (behind - 1) / STALE_AFTER))
    parts = tuple(Part(name, weight, values[name]) for name, weight in WEIGHTS.items())
    measured = [(part.weight, part.value) for part in parts if part.value is not None]
    if not measured:
        return Readiness(None, parts)
    total = sum(weight * value for weight, value in measured) / sum(weight for weight, _ in measured)
    return Readiness(round(100 * total), parts)


def _bucket_numbers(period: Any, bucket: Bucket) -> Any:  # noqa: ANN401 - pyarrow date32 and int64 arrays
    """`history.bucket_number`, vectorised."""
    if bucket == "month":
        return pc.add(pc.multiply(pc.year(period), pa.scalar(12)), pc.subtract(pc.month(period), pa.scalar(1)))
    ordinal = pc.add(pc.cast(pc.cast(period, pa.int32()), pa.int64()), pa.scalar(_EPOCH))
    if bucket == "day":
        return ordinal
    return pc.divide(pc.subtract(ordinal, pa.scalar(1)), pa.scalar(7))


def _bucket_start(number: int, bucket: Bucket) -> date:
    if bucket == "month":
        return date(number // 12, number % 12 + 1, 1)
    return date.fromordinal(number if bucket == "day" else number * 7 + 1)


_EPOCH = date(1970, 1, 1).toordinal()
