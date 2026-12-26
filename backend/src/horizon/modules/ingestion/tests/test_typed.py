"""Typed Parquet columns as canonical types: what each type becomes, and which rows do not fit."""

from __future__ import annotations

import random
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pyarrow as pa
import pytest

from horizon.core.canonical.contracts import Column, ColumnType
from horizon.modules.ingestion.domain.mapping import MappingOptions
from horizon.modules.ingestion.domain.typed import MAX_TEXT_BYTES, is_usable, typed


def read(values: Any, kind: ColumnType, **options: str) -> tuple[list[Any], list[int]]:  # noqa: ANN401
    """The canonical values, and the rows that do not fit."""
    converted, bad, empty = typed(values, Column("x", kind, False, ""), MappingOptions(**options))
    assert len(converted) == len(bad) == len(empty) == len(values)
    assert not any(b and e for b, e in zip(bad.to_pylist(), empty.to_pylist(), strict=True)), "a bad cell is not empty"
    return converted.to_pylist(), [row for row, is_bad in enumerate(bad.to_pylist()) if is_bad]


DAY = date(2026, 1, 5)
MIDNIGHT = datetime(2026, 1, 5)  # noqa: DTZ001 - a timestamp without a zone


@pytest.mark.parametrize(
    "values",
    [
        pa.array([DAY, None], pa.date32()),
        pa.array([DAY, None], pa.date64()),
        *(pa.array([MIDNIGHT, None], pa.timestamp(unit)) for unit in ("s", "ms", "us", "ns")),
        pa.array(["2026-01-05", " "]),
    ],
)
def test_dates_come_from_dates_and_from_midnights(values: Any) -> None:  # noqa: ANN401
    assert read(values, "date") == ([DAY, None], [])


def test_a_zoned_timestamp_is_read_on_its_own_calendar() -> None:
    midnight_in_sao_paulo = 1_767_582_000  # 2026-01-05T03:00:00Z
    local = pa.array([midnight_in_sao_paulo, None], pa.timestamp("s", "America/Sao_Paulo"))

    assert read(local, "date") == ([DAY, None], [])
    # The same instant without its zone is 03:00: refused, not moved to a day.
    assert read(pa.array([midnight_in_sao_paulo], pa.timestamp("s", "UTC")), "date") == ([None], [0])
    assert read(pa.array([midnight_in_sao_paulo, None], pa.timestamp("s", "Nowhere/Bad")), "date") == (
        [None, None],
        [0],
    )


def test_a_time_of_day_and_a_year_nobody_can_name_do_not_fit() -> None:
    assert read(pa.array([MIDNIGHT, datetime(2026, 1, 5, 0, 0, 1)]), "date") == ([DAY, None], [1])  # noqa: DTZ001
    ends = pa.array([-719162, -719163, 2932896, 2932897], pa.int32()).cast(pa.date32())  # years 1 and 9999, and out
    assert read(ends, "date") == ([date.min, None, date.max, None], [1, 3])
    for unit in ("s", "ms", "us"):
        for zone in (None, "Asia/Tokyo"):
            huge = pa.array([2**63 - 1, -(2**63)], pa.int64()).cast(pa.timestamp(unit, zone))
            assert read(huge, "date") == ([None, None], [0, 1])


def test_numbers_become_doubles() -> None:
    assert read(pa.array([1, None, -3], pa.int16()), "float64") == ([1.0, None, -3.0], [])
    assert read(pa.array([2**53 + 1, 2**63 - 1]), "float64") == ([float(2**53 + 1), float(2**63 - 1)], [])
    assert read(pa.array([1.5, None, float("nan"), float("inf")]), "float64") == ([1.5, None, None, None], [2, 3])
    assert read(pa.array(["1.234,5", "x", ""]), "float64", decimal_separator=",") == ([1234.5, None, None], [1])


@pytest.mark.parametrize("kind", [pa.decimal32(9, 4), pa.decimal64(15, 4), pa.decimal128(38, 4), pa.decimal128(38, 0)])
def test_a_decimal_becomes_the_double_its_text_is(kind: Any) -> None:  # noqa: ANN401
    rng = random.Random(1)  # noqa: S311 - test data
    digits = min(kind.precision, 15)
    values = [
        None if rng.random() < 0.1 else Decimal(rng.randrange(-(10**digits), 10**digits)).scaleb(-kind.scale)
        for _ in range(5_000)
    ]
    expected = [None if value is None else float(value) for value in values]
    array = pa.array(values, kind)

    assert read(array, "float64") == (expected, [])
    assert read(array.slice(7, 100), "float64") == (expected[7:107], [])


def test_a_large_decimal_is_near_the_double_its_text_is() -> None:
    values = [Decimal("99999999999999999999999999999999.9999"), Decimal("-12345678901234567.8901")]
    for kind in (pa.decimal128(38, 4), pa.decimal256(60, 4)):
        converted, bad = read(pa.array(values, kind), "float64")
        assert converted == pytest.approx([float(value) for value in values], rel=1e-15) and bad == []


def test_whole_numbers_keep_their_value_or_do_not_fit() -> None:
    assert read(pa.array([1, 2**64 - 1], pa.uint64()), "int64") == ([1, None], [1])
    assert read(pa.array([2.0, 2.5, 2.0**63, -(2.0**63), float("nan"), None]), "int64") == (
        [2, None, None, -(2**63), None, None],
        [1, 2, 4],
    )
    for kind in (pa.decimal64(18, 2), pa.decimal128(38, 2), pa.decimal256(60, 2)):
        assert read(pa.array([Decimal(2), Decimal("2.50"), None], kind), "int64") == ([2, None, None], [1])
    for full in (pa.decimal32(2, 1), pa.decimal128(2, 1), pa.decimal256(2, 1)):  # no digit left to round up to 10
        assert read(pa.array([Decimal("9.9"), Decimal("9.0")], full), "int64") == ([None, 9], [0])
    edge = [Decimal(2**63 - 1), Decimal(2**63), Decimal(-(2**63))]
    assert read(pa.array(edge, pa.decimal128(38, 0)), "int64") == ([2**63 - 1, None, -(2**63)], [1])
    assert read(pa.array(["7", "99999999999999999999", "1.5"]), "int64") == ([7, None, None], [1, 2])


def test_codes_may_be_whole_numbers() -> None:
    assert read(pa.array([7, None], pa.int32()), "string") == (["7", None], [])
    assert read(pa.array([Decimal(10) ** 20, None], pa.decimal128(38, 0)), "string") == (["1" + "0" * 20, None], [])
    assert read(pa.array([" A ", "", None]).dictionary_encode(), "string") == (["A", None, None], [])


def test_text_that_is_too_long_or_not_utf8_does_not_fit() -> None:
    offsets = pa.array([0, 2, 4, 6], pa.int32()).buffers()[1]
    broken = pa.Array.from_buffers(pa.string(), 3, [None, offsets, pa.py_buffer(b"ok\xff\xfeAB")])

    assert read(broken, "string") == (["ok", None, "AB"], [1])
    assert read(pa.array(["x" * MAX_TEXT_BYTES, "x" * (MAX_TEXT_BYTES + 1)]), "string")[1] == [1]


@pytest.mark.parametrize(
    ("kind", "usable"),
    [
        (pa.float64(), {"float64", "int64"}),
        (pa.bool_(), set()),
        (pa.binary(), set()),
        (pa.time64("us"), set()),
        (pa.duration("s"), set()),
        (pa.date32(), {"date"}),
        (pa.timestamp("us"), {"date"}),
        (pa.int8(), {"string", "int64", "float64"}),
        (pa.decimal128(10, 0), {"string", "int64", "float64"}),
        (pa.decimal128(10, 2), {"int64", "float64"}),
        (pa.string(), {"string", "date", "int64", "float64"}),
        (pa.null(), {"string", "date", "int64", "float64"}),
    ],
)
def test_which_types_may_hold_which_columns(kind: Any, usable: set[ColumnType]) -> None:  # noqa: ANN401
    kinds: tuple[ColumnType, ...] = ("string", "date", "int64", "float64")
    assert {name for name in kinds if is_usable(kind, Column("x", name, False, ""))} == usable
    for name in usable:
        assert read(pa.nulls(2, kind), name) == ([None, None], [])
