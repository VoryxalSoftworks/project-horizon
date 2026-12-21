"""Checks an Arrow table against a canonical contract. Vectorised (pyarrow.compute); never logs or returns
values, only rule names, counts and row numbers, since the values are the tenant's business data.

Large uploads are validated one period partition at a time and the reports merged (`merge_reports`): the
grain includes the period, so a duplicate can only be inside one partition, and memory stays bounded.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import (
    CODE_MAX_LENGTH,
    MUNICIPALITY_CODE,
    STATE_CODES,
    ColumnType,
    DatasetContract,
    Grain,
)

SAMPLE_ROWS = 10
CONTRACT_KEY = b"horizon.contract"
VERSION_KEY = b"horizon.contract_version"

_TYPES: dict[ColumnType, pa.DataType] = {
    "string": pa.string(),
    "date": pa.date32(),
    "int64": pa.int64(),
    "float64": pa.float64(),
}


@dataclass(frozen=True, slots=True)
class Violation:
    rule: str
    column: str | None
    rows: int  # rows that break the rule
    first_rows: tuple[int, ...]  # up to 10 of them, 0-based


@dataclass(frozen=True, slots=True)
class ValidationReport:
    dataset: str
    version: int
    rows: int
    violations: tuple[Violation, ...]

    @property
    def ok(self) -> bool:
        return not self.violations

    def counts(self) -> dict[tuple[str, str | None], int]:
        return {(v.rule, v.column): v.rows for v in self.violations}


def arrow_schema(contract: DatasetContract) -> pa.Schema:
    """The Arrow schema of a dataset, with the contract's name and version in its metadata."""
    fields = [pa.field(c.name, _TYPES[c.type], nullable=not c.required) for c in contract.columns]
    return pa.schema(
        fields, metadata={CONTRACT_KEY: contract.name.encode(), VERSION_KEY: str(contract.version).encode()}
    )


def validate(
    table: pa.Table, contract: DatasetContract, grain: Grain | None = None, *, first_row: int = 0
) -> ValidationReport:
    """Every rule the table breaks. `first_row` numbers the rows of a partition within the whole upload."""
    if contract.fact is not None:
        if grain is None:
            raise ValueError(f"{contract.name} is a fact dataset: declare its grain")
        grain.check(contract)
    elif grain is not None:
        grain.check(contract)  # raises: master datasets have no grain
    found = _Found(table.num_rows, first_row)
    conformed = _conformed(table, contract, found)
    if conformed is None:
        return found.report(contract)
    table = conformed
    for column in contract.columns:
        values = table.column(column.name)
        if column.required:
            found.add("null", column.name, pc.is_null(values))
        if column.allowed:
            found.add("not_allowed", column.name, _not_in(values, column.allowed))
        if column.code:
            found.add("bad_code", column.name, _bad_code(values))
        if column.type == "float64":
            found.add("not_finite", column.name, _known(pc.invert(pc.is_finite(values))))  # NaN is not a value
        if column.type == "string" and not column.code:
            found.add(
                "empty_text",
                column.name,
                _known(pc.equal(pc.utf8_length(pc.utf8_trim_whitespace(values)), pa.scalar(0))),
            )
        if column.minimum is not None or column.maximum is not None:
            found.add("out_of_range", column.name, _out_of_range(values, column.minimum, column.maximum))
        if column.pattern is not None:
            unmatched = pc.invert(pc.match_substring_regex(values, f"^{column.pattern}$"))
            found.add("bad_format", column.name, _known(unmatched))
    for earlier, later in contract.ordered:
        found.add("out_of_order", later, _known(pc.less(table.column(later), table.column(earlier))))
    if contract.places is not None:
        found.add("state_mismatch", contract.places[1], _outside_state(table, *contract.places))
    if contract.fact is not None and grain is not None:
        _fact_rules(table, contract, grain, found)
    else:
        found.duplicates("duplicate_key", table, list(contract.key))
    return found.report(contract)


def merge_reports(reports: Iterable[ValidationReport]) -> ValidationReport:
    """One report for an upload validated in partitions.

    Each partition must hold whole periods (all rows of a period in one partition): duplicates are found
    within a partition only, and the grain includes the period, so no duplicate can then cross partitions.
    """
    reports = list(reports)
    if not reports:
        raise ValueError("no reports to merge")
    merged: dict[tuple[str, str | None], tuple[int, list[int]]] = {}
    for report in reports:
        for violation in report.violations:
            rows, sample = merged.get((violation.rule, violation.column), (0, []))
            merged[(violation.rule, violation.column)] = (rows + violation.rows, [*sample, *violation.first_rows])
    violations = tuple(
        Violation(rule, column, rows, tuple(sorted(sample)[:SAMPLE_ROWS]))
        for (rule, column), (rows, sample) in merged.items()
    )
    first = reports[0]
    return ValidationReport(first.dataset, first.version, sum(r.rows for r in reports), violations)


class _Found:
    def __init__(self, rows: int, first_row: int) -> None:
        self.rows = rows
        self.first_row = first_row
        self.violations: list[Violation] = []

    def add(self, rule: str, column: str | None, mask: Any) -> None:  # noqa: ANN401 - a pyarrow boolean array
        count = pc.sum(mask).as_py() or 0
        if count:
            first = pc.indices_nonzero(mask).slice(0, SAMPLE_ROWS).to_pylist()
            self.violations.append(Violation(rule, column, count, tuple(self.first_row + i for i in first)))

    def all_rows(self, rule: str, column: str) -> None:
        self.violations.append(
            Violation(rule, column, self.rows, tuple(self.first_row + i for i in range(min(self.rows, SAMPLE_ROWS))))
        )

    def duplicates(self, rule: str, table: pa.Table, keys: list[str]) -> None:
        """Rows that repeat an earlier row's keys."""
        if not keys or table.num_rows == 0:
            return
        indexed = table.select(keys).append_column("__row", pa.array(range(table.num_rows), pa.int64()))
        groups = indexed.group_by(keys, use_threads=False).aggregate([("__row", "count"), ("__row", "max")])
        repeated = groups.filter(pc.greater(groups.column("__row_count"), pa.scalar(1)))
        if repeated.num_rows:
            count = int(pc.sum(repeated.column("__row_count")).as_py() or 0) - repeated.num_rows
            sample = sorted(int(row) for row in repeated.column("__row_max").to_pylist() if row is not None)[
                :SAMPLE_ROWS
            ]
            self.violations.append(Violation(rule, None, count, tuple(self.first_row + i for i in sample)))

    def report(self, contract: DatasetContract) -> ValidationReport:
        return ValidationReport(contract.name, contract.version, self.rows, tuple(self.violations))


def _conformed(table: pa.Table, contract: DatasetContract, found: _Found) -> pa.Table | None:
    """The table with every contract column, or None when names or types are wrong (the other rules need
    them right). An optional column may be left out: it is then all null."""
    names = set(table.column_names)
    for column in contract.columns:
        if column.name not in names:
            if column.required:
                found.all_rows("missing_column", column.name)
        elif table.schema.field(column.name).type != _TYPES[column.type]:
            found.all_rows("wrong_type", column.name)
    for name in table.column_names:
        if name not in contract.names:
            found.all_rows("unknown_column", name)  # never dropped silently: that would lose data
    if found.violations:
        return None
    for column in contract.columns:
        if column.name not in names:
            table = table.append_column(column.name, pa.nulls(table.num_rows).cast(_TYPES[column.type]))
    return table


def _known(mask: Any) -> Any:  # noqa: ANN401 - pyarrow arrays
    return pc.fill_null(mask, False)


def _not_in(values: Any, allowed: tuple[str, ...]) -> Any:  # noqa: ANN401
    outside = pc.invert(pc.is_in(values, value_set=pa.array(allowed, pa.string())))
    return pc.and_(pc.is_valid(values), outside)  # a null is the `null` rule's business, not this one


def _outside_state(table: pa.Table, state: str, municipality: str) -> Any:  # noqa: ANN401
    """Rows whose municipality code does not start with the code of their state, when both are set."""
    states = pa.array(list(STATE_CODES), pa.string())
    codes = pa.array(list(STATE_CODES.values()), pa.string())
    expected = pc.take(codes, pc.index_in(table.column(state), value_set=states))  # null for an unknown state
    found = table.column(municipality)
    prefix = pc.utf8_slice_codeunits(found, 0, 2)
    well_formed = pc.match_substring_regex(found, f"^{MUNICIPALITY_CODE}$")  # a bad code is `bad_format` only
    return _known(pc.and_(well_formed, pc.not_equal(prefix, expected)))


def _bad_code(values: Any) -> Any:  # noqa: ANN401
    length = pc.utf8_length(values)
    too_short_or_long = pc.or_(pc.less(length, pa.scalar(1)), pc.greater(length, pa.scalar(CODE_MAX_LENGTH)))
    padded = pc.not_equal(pc.utf8_trim_whitespace(values), values)
    nul = pc.match_substring(values, "\x00")  # valid text that PostgreSQL cannot store
    return _known(pc.or_(pc.or_(too_short_or_long, padded), nul))


def _out_of_range(values: Any, minimum: float | None, maximum: float | None) -> Any:  # noqa: ANN401
    masks = [_known(pc.less(values, pa.scalar(minimum)))] if minimum is not None else []
    if maximum is not None:
        masks.append(_known(pc.greater(values, pa.scalar(maximum))))
    mask = masks[0]
    for other in masks[1:]:
        mask = pc.or_(mask, other)
    return mask


def _fact_rules(table: pa.Table, contract: DatasetContract, grain: Grain, found: _Found) -> None:
    assert contract.fact is not None
    for key in contract.fact.keys:
        values = table.column(key)
        if key in grain.keys:
            if not contract.column(key).required:
                found.add("grain_key_missing", key, pc.is_null(values))
        else:
            found.add("outside_grain", key, pc.is_valid(values))
    period = table.column(contract.fact.period)
    if grain.bucket == "week":
        found.add("period_off_bucket", contract.fact.period, _known(pc.not_equal(pc.day_of_week(period), pa.scalar(0))))
    elif grain.bucket == "month":
        found.add("period_off_bucket", contract.fact.period, _known(pc.not_equal(pc.day(period), pa.scalar(1))))
    keys = [contract.fact.period, *(key for key in contract.fact.keys if key in grain.keys)]
    found.duplicates("duplicate_at_grain", table, keys)
    if "observation_state" in contract.names:
        state = table.column("observation_state")
        missing = _known(pc.equal(state, pa.scalar("missing")))
        recorded = _known(pc.is_in(state, value_set=pa.array(["observed", "censored"])))
        found.add("quantity_required", "quantity", pc.and_(recorded, pc.is_null(table.column("quantity"))))
        has_numbers = pc.or_(pc.is_valid(table.column("quantity")), pc.is_valid(table.column("value")))
        found.add("missing_has_quantity", "quantity", pc.and_(missing, has_numbers))
