"""Data quality of a batch's canonical table (02-data-platform §2.2): findings with a severity, and, for demand
history, what is known about each period of each series (01-domain-model §4.1).

Findings carry rule names, counts and row numbers, never a value. The counts per series name the series by its
codes, so the tenant knows where to look; they go to that tenant only and never to a log.

Everything is vectorised over a whole table: duplicates and gaps need all rows of a series together. A table of at
most `MAX_ROWS` rows is checked at once (`assess`). A larger one of a fact dataset is checked in pieces, each with all
rows of its series (`PiecewiseAssessment`), and the report is the one that `assess` would make.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, replace
from datetime import date
from enum import StrEnum
from typing import Any, cast

import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import Bucket, DatasetContract, Grain
from horizon.core.canonical.validation import SAMPLE_ROWS, ValidationReport, validate
from horizon.modules.ingestion.domain.history import (
    BatchProfile,
    is_small,
    period_sums,
    profile,
    profile_of,
    shifted_periods,
    stale_periods,
    unknown_rows,
)
from horizon.modules.ingestion.domain.snapshots import Window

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
    window: Window | None = None,
) -> QualityReport:
    """Every finding of `table`, which is in `contract`'s schema, and its counts per series. A period that
    starts after `today` is in the future.

    `known_codes` are the tenant's master data codes by key column; a column without any is not checked.
    `earlier` are the committed batches of the same dataset and grain, the oldest first. `window` is the one the batch
    declares: a row outside it blocks, since the commit replaces the window and nothing else."""
    if contract.fact is not None and grain is None:  # a mapping saved before grains were declared
        return grain_undeclared(table.num_rows)
    if contract.fact is None or grain is None:
        checked = validate(table, contract, grain)
        findings = _blocking(checked)
        _add_unknown(findings, table, contract.references, known_codes, unknown_code_severity)
        current = profile(table, contract)
        _compare_volume(findings, current, earlier)
        return QualityReport(table.num_rows, tuple(findings), None, (), current)

    checked, findings = _row_findings(table, contract, grain, today, known_codes, unknown_code_severity, window)
    period = contract.fact.period
    if table.num_rows == 0 or not _countable(checked, period, grain.keys):
        return QualityReport(table.num_rows, tuple(findings), None, ())
    totals: Totals | None = None
    series: tuple[SeriesCounts, ...] = ()
    if "observation_state" in contract.names:
        totals, series, _ = _series(table, contract, grain, period)
    current = profile(table, contract)
    _compare(findings, period, totals, current, earlier, grain.bucket, today)
    return QualityReport(table.num_rows, tuple(findings), totals, series, current)


def grain_undeclared(rows: int) -> QualityReport:
    return QualityReport(rows, (Finding("grain_undeclared", Severity.BLOCKING, None, rows),), None, ())


class PiecewiseAssessment:
    """`assess` for a fact table too large to hold, given piece by piece. Each piece has every row of its series, in the
    table's order, with the number each row has in the table. Memory holds one piece and the series listed so far."""

    def __init__(
        self,
        contract: DatasetContract,
        grain: Grain,
        *,
        today: date,
        known_codes: Mapping[str, pa.StringArray] | None = None,
        unknown_code_severity: Severity = Severity.WARNING,
        window: Window | None = None,
    ) -> None:
        assert contract.fact is not None
        self._contract = contract
        self._grain = grain
        self._period = contract.fact.period
        self._today = today
        self._known_codes = known_codes
        self._severity = unknown_code_severity
        self._window = window
        self._rows = 0
        self._found: dict[tuple[str, str | None], Finding] = {}
        self._countable = True
        self._totals: Totals | None = None
        self._series: list[tuple[int, int, int, SeriesCounts]] = []  # the worst first
        self._periods: dict[date, tuple[float | None, int]] = {}

    def add(self, table: pa.Table, rows: Any) -> None:  # noqa: ANN401 - a pyarrow int64 array
        """The next piece, and the number of each of its rows in the whole table."""
        self._rows += table.num_rows
        checked, findings = _row_findings(
            table, self._contract, self._grain, self._today, self._known_codes, self._severity, self._window
        )
        for finding in findings:
            self._merge(replace(finding, first_rows=tuple(rows[row].as_py() for row in finding.first_rows)))
        self._countable = self._countable and _countable(checked, self._period, self._grain.keys)
        if not self._countable or table.num_rows == 0:
            return
        for day, (value, row) in period_sums(table, self._contract).items():
            total, first = self._periods.get(day, (None, rows[row].as_py()))
            total = value if total is None else total if value is None else total + value
            self._periods[day] = total, min(first, rows[row].as_py())
        if "observation_state" in self._contract.names:
            totals, series, first_rows = _series(table, self._contract, self._grain, self._period)
            self._totals = totals if self._totals is None else _sum_totals(self._totals, totals)
            self._series += [
                (-one.missing, -one.longest_gap, row, one)
                for one, row in zip(series, rows.take(pa.array(first_rows, pa.int64())).to_pylist(), strict=True)
            ]
            self._series = sorted(self._series, key=lambda one: one[:3])[:MAX_SERIES]

    def refuse(self, rows: int) -> None:
        """A piece too large to check, though series are spread evenly: some of its series repeat their periods, or
        have far more of them than any history. It blocks the batch."""
        self._rows += rows
        self._merge(Finding("series_too_long", Severity.BLOCKING, None, rows))
        self._countable = False

    def finish(self, earlier: Sequence[BatchProfile] = ()) -> QualityReport:
        order = _rule_order(self._contract)
        findings = sorted(self._found.values(), key=lambda found: order[found.rule, found.column])
        if not self._countable or self._rows == 0:
            return QualityReport(self._rows, tuple(findings), None, ())
        current = profile_of(self._rows, self._periods)
        _compare(findings, self._period, self._totals, current, earlier, self._grain.bucket, self._today)
        series = tuple(one for *_, one in self._series)
        return QualityReport(self._rows, tuple(findings), self._totals, series, current)

    def _merge(self, finding: Finding) -> None:
        key = finding.rule, finding.column
        if (before := self._found.get(key)) is not None:
            first_rows = tuple(sorted((*before.first_rows, *finding.first_rows))[:SAMPLE_ROWS])
            finding = replace(finding, count=before.count + finding.count, first_rows=first_rows)
        self._found[key] = finding


def _rule_order(contract: DatasetContract) -> dict[tuple[str, str | None], int]:
    """The place of each finding about rows of a fact table in a report: the order in which `_row_findings` makes
    them."""
    assert contract.fact is not None
    by_column = ("null", "not_allowed", "bad_code", "not_finite", "empty_text", "out_of_range", "bad_format")
    rules: list[tuple[str, str | None]] = [(rule, column) for column in contract.names for rule in by_column]
    rules += [(rule, key) for key in contract.fact.keys for rule in ("grain_key_missing", "outside_grain")]
    rules += [("period_off_bucket", contract.fact.period), ("duplicate_at_grain", None)]
    rules += [("quantity_required", "quantity"), ("missing_has_quantity", "quantity")]
    rules += [("outside_window", contract.fact.period), ("future_period", contract.fact.period)]
    rules += [*(("unknown_code", key) for key in contract.fact.keys)]
    rules += [("negative_quantity", "quantity"), ("series_too_long", None)]
    return {rule: place for place, rule in enumerate(rules)}


def _sum_totals(one: Totals, other: Totals) -> Totals:
    return Totals(**{part.name: getattr(one, part.name) + getattr(other, part.name) for part in fields(Totals)})


def _blocking(checked: ValidationReport) -> list[Finding]:
    return [Finding(v.rule, Severity.BLOCKING, v.column, v.rows, v.first_rows) for v in checked.violations]


def _row_findings(
    table: pa.Table,
    contract: DatasetContract,
    grain: Grain,
    today: date,
    known_codes: Mapping[str, pa.StringArray] | None,
    unknown_code_severity: Severity,
    window: Window | None,
) -> tuple[ValidationReport, list[Finding]]:
    """What is wrong with rows of a fact table, whatever the other series are."""
    assert contract.fact is not None
    checked = validate(table, contract, grain)
    findings = _blocking(checked)
    period = contract.fact.period
    if window is not None:
        days = table.column(period)
        outside = pc.or_(pc.less(days, pa.scalar(window.first)), pc.greater(days, pa.scalar(window.last)))
        _add(findings, "outside_window", Severity.BLOCKING, period, outside)
    _add(findings, "future_period", Severity.BLOCKING, period, pc.greater(table.column(period), pa.scalar(today)))
    keys = [key for key in contract.fact.keys if key in grain.keys]
    _add_unknown(findings, table, keys, known_codes, unknown_code_severity)
    if "observation_state" in contract.names:
        negative = pc.less(table.column("quantity"), pa.scalar(0.0))
        _add(findings, "negative_quantity", Severity.INFO, "quantity", negative)
    return checked, findings


def _compare(
    findings: list[Finding],
    period: str,
    totals: Totals | None,
    current: BatchProfile,
    earlier: Sequence[BatchProfile],
    bucket: Bucket,
    today: date,
) -> None:
    """The findings about the batch as a whole."""
    if totals is not None and totals.missing:
        findings.append(Finding("gaps", Severity.WARNING, period, totals.missing))
    _compare_volume(findings, current, earlier)
    if shifted := shifted_periods(current, earlier, bucket):
        rows = tuple(current.first_rows[day] for day in shifted[:SAMPLE_ROWS])
        findings.append(Finding("distribution_shift", Severity.WARNING, period, len(shifted), rows))
    if (behind := stale_periods(current, earlier, bucket, today)) is not None:
        findings.append(Finding("stale_data", Severity.WARNING, period, behind))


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
) -> tuple[Totals, tuple[SeriesCounts, ...], list[int]]:
    """The totals, the series with the most missing periods, and the first row of each of those."""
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
    series_listed = tuple(
        SeriesCounts(
            keys=code,
            first_period=_period_start(line["index"], grain.bucket),
            last_period=_period_start(line["index"] + line["periods"] - 1, grain.bucket),
            **{name: line[name] for name in ("periods", "observed", "zeros", "censored", "missing", "longest_gap")},
        )
        for code, line in zip(codes, listed.to_pylist(), strict=True)
    )
    return totals, series_listed, cast(list[int], listed.column("row").to_pylist())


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
