"""Typed columns: turn the columns of a Parquet batch into the canonical types without going through text.

- A value that does not fit is a problem with its row number, as in a CSV: it is never rounded, cut or made null.
- A date comes from a date, or from a timestamp at midnight. A timestamp with a zone is read on that zone's calendar.
- A decimal becomes the nearest double, as the same number in a CSV does: exactly up to 15 digits. Beyond, the last bit
  may differ.
- A code may be stored as an integer. Not as a float, a date or a boolean: `1.0` and `1` would be two codes.
- Text columns follow the rules and the mapping's options of a CSV (`domain.conform`). They arrive as dictionaries, so a
  long text repeated in many rows is checked once, before any row of it is made.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import Column, DatasetContract
from horizon.core.canonical.validation import arrow_schema
from horizon.modules.ingestion.domain.conform import FIRST_ROWS, cleaned, count, first_rows, typed_text
from horizon.modules.ingestion.domain.errors import Problem
from horizon.modules.ingestion.domain.mapping import ColumnMapping, MappingOptions

MAX_TEXT_BYTES = 64 * 1024  # of one cell
_PER_DAY = {"s": 86_400, "ms": 86_400_000, "us": 86_400_000_000, "ns": 86_400_000_000_000}
_EPOCH = date(1970, 1, 1).toordinal()
_FIRST_DAY = date.min.toordinal() - _EPOCH
_LAST_DAY = date.max.toordinal() - _EPOCH
_EXACT = 2**53  # every whole number up to it is a double
_EXACT_SCALE = 22  # so is every power of ten up to this one
_INT64 = (-(2**63), 2**63 - 1)

Typed = tuple[Any, Any, Any]  # the values in the contract's type; which do not fit; which are empty


def is_text(kind: pa.DataType) -> bool:
    if pa.types.is_dictionary(kind):
        kind = kind.value_type
    return pa.types.is_string(kind) or pa.types.is_large_string(kind) or pa.types.is_string_view(kind)


def is_usable(kind: pa.DataType, column: Column) -> bool:
    """Whether a file's column of type `kind` can hold `column`: some of its values may still not fit."""
    if is_text(kind) or pa.types.is_null(kind):
        return True
    if column.type == "date":
        return pa.types.is_date(kind) or pa.types.is_timestamp(kind)
    if column.type == "string":
        return pa.types.is_integer(kind) or (pa.types.is_decimal(kind) and kind.scale == 0)
    return pa.types.is_integer(kind) or pa.types.is_floating(kind) or pa.types.is_decimal(kind)


class TypedConformer:
    """Conforms a file's batches one after the other, and adds up their problems. Row numbers count the file's rows from
    0, whatever batch or row group they are in."""

    def __init__(self, mapping: ColumnMapping, contract: DatasetContract) -> None:
        self._mapping = mapping
        self._contract = contract
        self._schema = arrow_schema(contract)
        self._found: dict[tuple[str, str], tuple[int, tuple[int, ...]]] = {}
        self.rows = 0

    def unusable(self, types: Mapping[str, pa.DataType], rows: int) -> list[Problem]:
        """A problem over all of the file's `rows` for each mapped column whose type cannot hold its values."""
        return [
            Problem("type", column.name, rows, tuple(range(min(rows, FIRST_ROWS))))
            for column in self._contract.columns
            if (source := self._mapping.columns.get(column.name)) is not None and not is_usable(types[source], column)
        ]

    def add(self, batch: Mapping[str, Any], rows: int) -> pa.Table | None:
        """The next `rows` rows, by source column, in the contract's schema; None once the file has a problem."""
        arrays: list[Any] = []
        for column, target in zip(self._contract.columns, self._schema, strict=True):
            if column.name in self._mapping.columns:
                source = batch[self._mapping.columns[column.name]]
            elif column.name in self._mapping.constants:
                source = pa.repeat(pa.scalar(self._mapping.constants[column.name], pa.string()), rows)
            else:
                arrays.append(pa.nulls(rows, target.type))
                continue
            values, bad, empty = typed(source, column, self._mapping.options)
            self._add("type", column.name, bad)
            if column.required:
                self._add("required", column.name, empty)
            arrays.append(values)
        self.rows += rows
        return None if self._found else pa.Table.from_arrays(arrays, schema=self._schema)

    @property
    def problems(self) -> list[Problem]:
        rules = ("type", "required")
        return [
            Problem(rule, column.name, *self._found[rule, column.name])
            for column in self._contract.columns
            for rule in rules
            if (rule, column.name) in self._found
        ]

    def _add(self, rule: str, column: str, mask: Any) -> None:  # noqa: ANN401 - a pyarrow boolean array
        if found := count(mask):
            rows, first = self._found.get((rule, column), (0, ()))
            here = tuple(self.rows + row for row in first_rows(mask)) if len(first) < FIRST_ROWS else ()
            self._found[rule, column] = (rows + found, (*first, *here)[:FIRST_ROWS])


def typed(values: Any, column: Column, options: MappingOptions) -> Typed:  # noqa: ANN401 - a pyarrow array
    kind = values.type
    if is_text(kind):
        return _from_text(values, column, options)
    empty = pc.is_null(values)
    if pa.types.is_null(kind):
        return pa.nulls(len(values), _TARGETS[column.type]), _none(len(values)), empty
    if column.type == "string":
        return pc.cast(values, pa.string()), _none(len(values)), empty
    if column.type == "date":
        converted, fits = _date(values)
    elif column.type == "int64":
        converted, fits = _whole(values)
    else:
        converted, fits = _double(values)
    return converted, pc.and_not(pc.is_valid(values), pc.fill_null(fits, False)), empty


_TARGETS: dict[str, Any] = {"string": pa.string(), "date": pa.date32(), "int64": pa.int64(), "float64": pa.float64()}


def _none(rows: int) -> Any:  # noqa: ANN401 - a pyarrow boolean array
    return pa.repeat(False, rows)


def _only(values: Any, mask: Any) -> Any:  # noqa: ANN401 - pyarrow arrays
    """The values where `mask` is true, null elsewhere."""
    return pc.if_else(pc.fill_null(mask, False), values, pa.scalar(None, values.type))


def _within(values: Any, low: Any, high: Any) -> Any:  # noqa: ANN401 - pyarrow arrays and scalars
    return pc.and_(pc.greater_equal(values, low), pc.less_equal(values, high))


def _from_text(values: Any, column: Column, options: MappingOptions) -> Typed:  # noqa: ANN401 - a pyarrow array
    encoded = values if pa.types.is_dictionary(values.type) else values.dictionary_encode()
    words, refused = _readable(encoded.dictionary)
    text = cleaned(words)
    converted, bad = typed_text(text, column, options)
    bad = pc.or_(pc.fill_null(bad, False), refused)
    empty = pc.and_not(pc.is_null(text), refused)
    rows = encoded.indices
    return pc.take(converted, rows), pc.fill_null(pc.take(bad, rows), False), pc.fill_null(pc.take(empty, rows), True)


def _readable(words: Any) -> tuple[Any, Any]:  # noqa: ANN401 - pyarrow arrays
    """The words as strings, null where a word is too long or is not UTF-8, and a mask of those."""
    raw = pc.cast(words, pa.large_binary() if pa.types.is_large_string(words.type) else pa.binary())
    refused = pc.fill_null(pc.greater(pc.binary_length(raw), pa.scalar(MAX_TEXT_BYTES)), False)
    raw = _only(raw, pc.invert(refused))
    try:
        return pc.cast(raw, pa.string()), refused
    except pa.ArrowInvalid:  # not UTF-8 somewhere: find where
        refused = pc.or_(refused, pa.array([not _is_utf8(word) for word in raw.to_pylist()], pa.bool_()))
        return pc.cast(_only(raw, pc.invert(refused)), pa.string()), refused


def _is_utf8(word: bytes | None) -> bool:
    try:
        return word is None or word.decode("utf-8") is not None
    except UnicodeDecodeError:
        return False


def _date(values: Any) -> tuple[Any, Any]:  # noqa: ANN401 - pyarrow arrays
    """Days of the years 1 to 9999, the ones the rest of the platform can name."""
    kind = values.type
    if pa.types.is_date32(kind):
        days = pc.cast(values, pa.int32())
        fits = _within(days, pa.scalar(_FIRST_DAY, pa.int32()), pa.scalar(_LAST_DAY, pa.int32()))
        return _only(values, fits), fits
    if pa.types.is_date64(kind):
        kind = pa.timestamp("ms")
        values = pc.cast(pc.cast(values, pa.int64()), kind)
    per_day = _PER_DAY[kind.unit]
    # The years are checked first, a day in from both ends: a zone's offset then cannot leave them.
    low, high = max((_FIRST_DAY + 1) * per_day, _INT64[0]), min(_LAST_DAY * per_day - 1, _INT64[1])
    named = _only(values, _within(pc.cast(values, pa.int64()), pa.scalar(low), pa.scalar(high)))
    if kind.tz is not None:
        try:
            named = pc.local_timestamp(named)
        except pa.ArrowInvalid:  # a zone that does not exist: which day it is cannot be known
            return pa.nulls(len(values), pa.date32()), pa.repeat(False, len(values))
    ticks = pc.cast(named, pa.int64())
    days = pc.divide(ticks, pa.scalar(per_day))
    fits = pc.equal(pc.multiply(days, pa.scalar(per_day)), ticks)  # midnight
    return pc.cast(pc.cast(_only(days, fits), pa.int32()), pa.date32()), fits


def _whole(values: Any) -> tuple[Any, Any]:  # noqa: ANN401 - pyarrow arrays
    kind = values.type
    if pa.types.is_floating(kind):
        values = pc.cast(values, pa.float64())
        inside = pc.and_(pc.greater_equal(values, pa.scalar(-(2.0**63))), pc.less(values, pa.scalar(2.0**63)))
        fits = pc.and_(inside, pc.equal(pc.trunc(values), values))
    elif pa.types.is_decimal(kind):
        values = _wide(values)
        low, high = (pa.scalar(Decimal(end), pa.decimal256(19, 0)) for end in _INT64)
        roomy = pc.cast(values, pa.decimal256(76, kind.scale))  # rounding 9.9 needs one digit more than it has
        fits = pc.and_(_within(values, low, high), pc.equal(pc.round(roomy), roomy))
    elif pa.types.is_uint64(kind):
        fits = pc.less_equal(values, pa.scalar(_INT64[1], pa.uint64()))
    else:
        fits = pc.is_valid(values)
    return pc.cast(_only(values, fits), pa.int64(), safe=False), fits


def _double(values: Any) -> tuple[Any, Any]:  # noqa: ANN401 - pyarrow arrays
    kind = values.type
    if pa.types.is_decimal(kind):
        return _decimal_as_double(_wide(values)), pc.is_valid(values)
    converted = pc.cast(values, pa.float64(), safe=False)  # the nearest double of a large integer
    fits = pc.is_finite(converted)
    return _only(converted, fits), fits


def _wide(values: Any) -> Any:  # noqa: ANN401 - pyarrow arrays
    """Decimals of 32 or 64 bits as 128: fewer functions take the narrow ones."""
    kind = values.type
    if pa.types.is_decimal32(kind) or pa.types.is_decimal64(kind):
        return pc.cast(values, pa.decimal128(kind.precision, kind.scale))
    return values


def _decimal_as_double(values: Any) -> Any:  # noqa: ANN401 - pyarrow arrays
    """The nearest double where the decimal's digits are a whole number up to 2**53. The library's own cast multiplies
    by an inexact power of ten, and often misses the last bit."""
    near = pc.cast(values, pa.float64())
    scale = values.type.scale
    if not pa.types.is_decimal128(values.type) or not 0 <= scale <= _EXACT_SCALE:
        return near
    rows = len(values)
    halves = pa.Array.from_buffers(pa.int64(), 2 * rows, [None, values.buffers()[1]], offset=2 * values.offset)
    low = halves.take(pa.array(range(0, 2 * rows, 2), pa.int64()))
    high = halves.take(pa.array(range(1, 2 * rows, 2), pa.int64()))
    exact = pc.and_(
        _within(low, pa.scalar(-_EXACT), pa.scalar(_EXACT)),
        pc.equal(high, pc.if_else(pc.less(low, pa.scalar(0)), pa.scalar(-1), pa.scalar(0))),
    )
    digits = pc.cast(_only(low, exact), pa.float64())
    quotient = pc.divide(digits, pa.scalar(10.0**scale))
    return pc.if_else(pc.and_(exact, pc.is_valid(values)), quotient, near)
