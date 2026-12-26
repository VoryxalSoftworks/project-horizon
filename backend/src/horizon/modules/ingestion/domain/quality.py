"""Data quality of a batch's canonical table (02-data-platform §2.2): findings with a severity, and, for demand
history, what is known about each period of each series (01-domain-model §4.1).

Findings carry rule names, counts and row numbers, never a value. The counts per series name the series by its
codes, so the tenant knows where to look; they go to that tenant only and never to a log.

Everything is vectorised over the whole table: duplicates and gaps need all rows of a series together, and a
file's table (at most `MAX_ROWS` rows) fits in memory.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import Bucket, DatasetContract, Grain
from horizon.core.canonical.validation import SAMPLE_ROWS, ValidationReport, validate
from horizon.modules.ingestion.domain.history import (
    BatchProfile,
    is_small,
    profile,
    shifted_periods,
    stale_periods,
    unknown_rows,
)

MAX_SERIES = 50_000  # series listed per report, the worst gaps first; the totals cover every series


class Severity(StrEnum):
    BLOCKING = "blocking"  # the batch is quarantined
    WARNING = "warning"
    INFO = "info"


@dataclass(frozen=True, slots=True)
class Finding:
    rule: str
    severity: Severity
    column: str | None
    count: int  # rows that break the rule; for `gaps`, `distribution_shift` and `stale_data`, periods
    first_rows: tuple[int, ...] = ()  # up to 10, from 0, after the header

    def as_dict(self) -> dict[str, object]:
        return {
            "rule": self.rule,
            "severity": self.severity.value,
            "column": self.column,
            "count": self.count,
            "first_rows": list(self.first_rows),
        }


@dataclass(frozen=True, slots=True)
class SeriesCounts:
    """One series between its first and last row. `observed + censored + missing == periods`."""

    keys: Mapping[str, str]  # the grain's key columns and this series' codes
    first_period: date
    last_period: date
    periods: int
    observed: int  # recorded, zeros included
    zeros: int  # recorded as zero
    censored: int  # limited by a stockout
    missing: int  # no row, or a row marked missing; never read as zero
    longest_gap: int  # consecutive missing periods


@dataclass(frozen=True, slots=True)
class Totals:
    """The counts summed over every series, listed or not."""

    series: int
    series_with_gaps: int
    periods: int
    observed: int
    zeros: int
    censored: int
    missing: int


@dataclass(frozen=True, slots=True)
class QualityReport:
    rows: int
    findings: tuple[Finding, ...]
    totals: Totals | None  # None when the dataset has no observation states, or its grain is broken
    series: tuple[SeriesCounts, ...]
    profile: BatchProfile | None = None  # what later batches are compared with; None when the grain is broken

    @property
    def blocked(self) -> bool:
        return any(finding.severity is Severity.BLOCKING for finding in self.findings)


def assess(
    table: pa.Table,
    contract: DatasetContract,
    grain: Grain | None,
    *,
    today: date,
    known_codes: Mapping[str, pa.StringArray] | None = None,
    unknown_code_severity: Severity = Severity.WARNING,
    earlier: Sequence[BatchProfile] = (),
) -> QualityReport:
    """Every finding of `table`, which is in `contract`'s schema, and its counts per series. A period that
    starts after `today` is in the future.

    `known_codes` are the tenant's master data codes by key column; a column without any is not checked.
    `earlier` are the committed batches of the same dataset and grain, the oldest first."""
    if contract.fact is not None and grain is None:  # a mapping saved before grains were declared
        finding = Finding("grain_undeclared", Severity.BLOCKING, None, table.num_rows)
        return QualityReport(table.num_rows, (finding,), None, ())
    checked = validate(table, contract, grain)
    findings = [Finding(v.rule, Severity.BLOCKING, v.column, v.rows, v.first_rows) for v in checked.violations]
    if contract.fact is None or grain is None:
        _add_unknown(findings, table, contract.references, known_codes, unknown_code_severity)
        current = profile(table, contract)
        _compare_volume(findings, current, earlier)
        return QualityReport(table.num_rows, tuple(findings), None, (), current)

    period = contract.fact.period
    _add(findings, "future_period", Severity.BLOCKING, period, pc.greater(table.column(period), pa.scalar(today)))
    keys = [key for key in contract.fact.keys if key in grain.keys]
    _add_unknown(findings, table, keys, known_codes, unknown_code_severity)
    observations = "observation_state" in contract.names
    if observations:
        negative = pc.less(table.column("quantity"), pa.scalar(0.0))
        _add(findings, "negative_quantity", Severity.INFO, "quantity", negative)
    if table.num_rows == 0 or not _countable(checked, period, grain.keys):
        return QualityReport(table.num_rows, tuple(findings), None, ())
    totals, series = _series(table, contract, grain, period) if observations else (None, ())
    if totals is not None and totals.missing:
        findings.append(Finding("gaps", Severity.WARNING, period, totals.missing))
    current = profile(table, contract)
    _compare_volume(findings, current, earlier)
    if shifted := shifted_periods(current, earlier, grain.bucket):
        rows = tuple(current.first_rows[day] for day in shifted[:SAMPLE_ROWS])
        findings.append(Finding("distribution_shift", Severity.WARNING, period, len(shifted), rows))
    if (behind := stale_periods(current, earlier, grain.bucket, today)) is not None:
        findings.append(Finding("stale_data", Severity.WARNING, period, behind))
    return QualityReport(table.num_rows, tuple(findings), totals, series, current)


def _add(findings: list[Finding], rule: str, severity: Severity, column: str, mask: Any) -> None:  # noqa: ANN401
    count = int(pc.sum(mask).as_py() or 0)
    if count:
        rows = pc.indices_nonzero(mask).slice(0, SAMPLE_ROWS).to_pylist()
        findings.append(Finding(rule, severity, column, count, tuple(int(i) for i in rows if i is not None)))


def _add_unknown(
    findings: list[Finding],
    table: pa.Table,
    keys: Sequence[str],
    known_codes: Mapping[str, pa.StringArray] | None,
    severity: Severity,
) -> None:
    for key in keys:
        known = (known_codes or {}).get(key)
        if known is not None and len(known):
            _add(findings, "unknown_code", severity, key, unknown_rows(table.column(key), known))


def _compare_volume(findings: list[Finding], current: BatchProfile, earlier: Sequence[BatchProfile]) -> None:
    if is_small(current.rows, earlier):
        findings.append(Finding("volume_anomaly", Severity.WARNING, None, current.rows))


def _countable(checked: ValidationReport, period: str, keys: frozenset[str]) -> bool:
    """Whether each row is one period of one series with a known state. Otherwise counts would mislead."""
    broken = {"grain_key_missing", "outside_grain", "period_off_bucket", "duplicate_at_grain"}
    return not any(
        v.rule in broken or v.column in (period, "observation_state") or (v.rule == "bad_code" and v.column in keys)
        for v in checked.violations
    )


def _series(
    table: pa.Table, contract: DatasetContract, grain: Grain, period: str
) -> tuple[Totals, tuple[SeriesCounts, ...]]:
    assert contract.fact is not None
    keys = [key for key in contract.fact.keys if key in grain.keys]
    state = table.column("observation_state")
    recorded = pc.not_equal(state, pa.scalar("missing"))
    observed = pc.equal(state, pa.scalar("observed"))
    is_zero = pc.is_in(table.column("quantity"), value_set=pa.array([0.0, -0.0]))  # no null: without a quantity, false
    zero = pc.and_(observed, is_zero)
    series = _series_ids(table, keys)
    index = _period_index(table.column(period), grain.bucket)
    per_series = (
        pa.table(
            {
                "series": series,
                "index": index,
                "row": pa.array(range(table.num_rows), pa.int64()),
                "observed": pc.cast(observed, pa.int64()),
                "zeros": pc.cast(zero, pa.int64()),
                "censored": pc.cast(pc.equal(state, pa.scalar("censored")), pa.int64()),
            }
        )
        .group_by("series")
        .aggregate(
            [
                ("index", "min"),
                ("index", "max"),
                ("row", "min"),
                ("observed", "sum"),
                ("zeros", "sum"),
                ("censored", "sum"),
            ]
        )
        .sort_by("series")  # the ids are 0…n-1, so a series' id is now its position
    )
    first = per_series.column("index_min")
    periods = pc.add(pc.subtract(per_series.column("index_max"), first), pa.scalar(1))
    known = pc.add(per_series.column("observed_sum"), per_series.column("censored_sum"))
    missing = pc.subtract(periods, known)
    position = pc.add(pc.subtract(index, pc.take(first, series)), pa.scalar(1))
    longest = _longest_gaps(pc.filter(series, recorded), pc.filter(position, recorded), periods)

    totals = Totals(
        series=per_series.num_rows,
        series_with_gaps=_sum(pc.cast(pc.greater(missing, pa.scalar(0)), pa.int64())),
        periods=_sum(periods),
        observed=_sum(per_series.column("observed_sum")),
        zeros=_sum(per_series.column("zeros_sum")),
        censored=_sum(per_series.column("censored_sum")),
        missing=_sum(missing),
    )
    counts = pa.table(
        {
            "periods": periods,
            "observed": per_series.column("observed_sum"),
            "zeros": per_series.column("zeros_sum"),
            "censored": per_series.column("censored_sum"),
            "missing": missing,
            "longest_gap": longest,
            "index": first,
            "row": per_series.column("row_min"),
        }
    )
    worst = pc.sort_indices(
        counts, sort_keys=[("missing", "descending"), ("longest_gap", "descending"), ("row", "ascending")]
    ).slice(0, MAX_SERIES)
    listed = counts.take(worst)
    codes = table.select(keys).take(listed.column("row")).to_pylist()
    return totals, tuple(
        SeriesCounts(
            keys=code,
            first_period=_period_start(line["index"], grain.bucket),
            last_period=_period_start(line["index"] + line["periods"] - 1, grain.bucket),
            **{name: line[name] for name in ("periods", "observed", "zeros", "censored", "missing", "longest_gap")},
        )
        for code, line in zip(codes, listed.to_pylist(), strict=True)
    )


def _series_ids(table: pa.Table, keys: list[str]) -> Any:  # noqa: ANN401 - a pyarrow int64 array
    """Each row's series as a dense number. One key is folded in at a time and the result made dense again, so
    a number stays below rows², far inside 64 bits, whatever the number of keys."""
    series: Any = None
    for key in keys:
        encoded: Any = table.column(key).combine_chunks().dictionary_encode()
        codes = pc.cast(encoded.indices, pa.int64())
        if series is not None:
            width = pa.scalar(len(encoded.dictionary), pa.int64())
            codes = pc.cast(pc.add(pc.multiply(series, width), codes).dictionary_encode().indices, pa.int64())
        series = codes
    return series


def _longest_gaps(series: Any, position: Any, periods: Any) -> Any:  # noqa: ANN401 - pyarrow int64 arrays
    """The most consecutive missing periods of each series, in series order. `position` is a recorded row's
    place in its series, from 1. Positions 0 and periods + 1 are added to every series, so a gap at either
    end, or a series with nothing recorded, is a distance between two positions like any other."""
    every = pa.array(range(len(periods)), pa.int64())
    width = pa.scalar(int(pc.max(periods).as_py() or 0) + 2, pa.int64())
    start = pc.multiply(every, width)
    end = pc.add(pc.add(start, periods), pa.scalar(1))
    places = pa.chunked_array([*_chunks(pc.add(pc.multiply(series, width), position)), *_chunks(start), *_chunks(end)])
    ordered = pc.take(places, pc.sort_indices(places)).combine_chunks()
    before, after = ordered.slice(0, len(ordered) - 1), ordered.slice(1)
    owner = pc.divide(before, width)
    same = pc.equal(owner, pc.divide(after, width))
    gaps = pa.table({"series": owner, "gap": pc.subtract(pc.subtract(after, before), pa.scalar(1))}).filter(same)
    return gaps.group_by("series").aggregate([("gap", "max")]).sort_by("series").column("gap_max")


def _chunks(values: Any) -> list[Any]:  # noqa: ANN401 - a pyarrow array, chunked or not
    return values.chunks if isinstance(values, pa.ChunkedArray) else [values]


def _period_index(period: Any, bucket: Bucket) -> Any:  # noqa: ANN401 - a pyarrow date32 array
    """Consecutive numbers for consecutive periods. Weeks start on a Monday (`period_off_bucket` says so)."""
    if bucket == "month":
        return pc.add(pc.multiply(pc.year(period), pa.scalar(12)), pc.subtract(pc.month(period), pa.scalar(1)))
    days = pc.cast(pc.cast(period, pa.int32()), pa.int64())
    if bucket == "day":
        return days
    return pc.divide(pc.add(days, pa.scalar(3)), pa.scalar(7))  # 1969-12-29, day -3, is the Monday of week 0


def _period_start(index: int, bucket: Bucket) -> date:
    if bucket == "month":
        return date(index // 12, index % 12 + 1, 1)
    days = index if bucket == "day" else index * 7 - 3
    return date.fromordinal(_EPOCH + days)


_EPOCH = date(1970, 1, 1).toordinal()


def _sum(values: Any) -> int:  # noqa: ANN401 - a pyarrow int64 array
    return int(pc.sum(values).as_py() or 0)
