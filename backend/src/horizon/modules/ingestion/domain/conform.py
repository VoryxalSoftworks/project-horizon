"""Conform: turn a file's text columns into a table in a dataset's canonical schema (02-data-platform §2).

Every source value arrives as text. Text is trimmed and an empty cell is missing (null), never zero. A value
that is not text of its column's type, or a required column left empty, is a problem: conforming reports
every problem with counts and row numbers, and stores nothing. Data quality rules beyond the schema (grain,
duplicates, allowed codes) run later, on the conformed table (`domain.quality`).
"""

from __future__ import annotations

from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import Column, DatasetContract
from horizon.core.canonical.validation import arrow_schema
from horizon.modules.ingestion.domain.errors import ConformFailed, Problem
from horizon.modules.ingestion.domain.mapping import ColumnMapping, MappingOptions

FIRST_ROWS = 10
# A number is digits with an optional fraction, optionally grouped in thousands by the other separator:
# "1.234,56" with a decimal comma, "1,234.56" with a decimal point. "1,5" with a decimal point is not "15".
_NUMBER = {
    ",": r"^[+-]?(?:\d{1,3}(?:\.\d{3})+|\d+)(?:,\d+)?$",
    ".": r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$",
}
_WHOLE = {
    ",": r"^[+-]?(?:\d{1,3}(?:\.\d{3})+|\d+)$",
    ".": r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)$",
}


def conform(table: pa.Table, mapping: ColumnMapping, contract: DatasetContract) -> pa.Table:
    """`table` (text columns named as the file's header) as a table in `contract`'s schema. Raises
    `ConformFailed` with every problem when any row does not fit."""
    rows = table.num_rows
    schema = arrow_schema(contract)
    arrays: list[Any] = []
    problems: list[Problem] = []
    for column, target in zip(contract.columns, schema, strict=True):
        if column.name in mapping.columns:
            text = _cleaned(table.column(mapping.columns[column.name]).combine_chunks())
        elif column.name in mapping.constants:
            text = _cleaned(pa.array([mapping.constants[column.name]] * rows, pa.string()))
        else:
            arrays.append(pa.nulls(rows, target.type))
            continue
        typed, bad = _typed(text, column, mapping.options)
        if (count := _count(bad)) > 0:
            problems.append(Problem("type", column.name, count, _first(bad)))
        if column.required:
            empty = pc.is_null(text)
            if (count := _count(empty)) > 0:
                problems.append(Problem("required", column.name, count, _first(empty)))
        arrays.append(typed)
    if problems:
        raise ConformFailed(problems)
    return pa.Table.from_arrays(arrays, schema=schema)


def _cleaned(text: Any) -> Any:  # noqa: ANN401 - pyarrow arrays
    trimmed = pc.utf8_trim_whitespace(text)
    return pc.if_else(pc.equal(trimmed, pa.scalar("")), pa.scalar(None, pa.string()), trimmed)


def _typed(text: Any, column: Column, options: MappingOptions) -> tuple[Any, Any]:  # noqa: ANN401 - pyarrow arrays
    """The column in its contract type, and a mask of the cells whose text is not of that type."""
    if column.type == "string":
        return text, pa.array([False] * len(text))
    if column.type == "date":
        parsed = pc.strptime(text, format=options.date_format, unit="s", error_is_null=True)
        parsed = pc.if_else(pc.less(pc.year(parsed), pa.scalar(1)), pa.scalar(None, parsed.type), parsed)  # no year 0
        bad = pc.and_(pc.is_valid(text), pc.is_null(parsed))
        return pc.cast(parsed, pa.date32()), bad
    pattern = (_WHOLE if column.type == "int64" else _NUMBER)[options.decimal_separator]
    fits = pc.match_substring_regex(text, pattern)
    bad = pc.and_(pc.is_valid(text), pc.invert(pc.fill_null(fits, False)))
    grouping = "." if options.decimal_separator == "," else ","
    plain = pc.replace_substring(pc.if_else(fits, text, pa.scalar(None, pa.string())), grouping, "")
    plain = pc.replace_substring(plain, options.decimal_separator, ".")
    return pc.cast(plain, pa.int64() if column.type == "int64" else pa.float64()), bad


def _count(mask: Any) -> int:  # noqa: ANN401 - a pyarrow boolean array
    return int(pc.sum(mask).as_py() or 0)


def _first(mask: Any) -> tuple[int, ...]:  # noqa: ANN401 - a pyarrow boolean array
    indices = pc.indices_nonzero(mask).slice(0, FIRST_ROWS)
    return tuple(int(i) for i in indices.to_pylist() if i is not None)
