"""Reading tenants' files: every value as text, formulas never evaluated, oversized input refused."""

import io
import zipfile
from datetime import date

import pytest

from horizon.modules.ingestion.domain.mapping import MappingOptions
from horizon.modules.ingestion.domain.uploads import FileFormat
from horizon.modules.ingestion.infrastructure import parsing
from horizon.modules.ingestion.infrastructure.parsing import TooManyRows, UnreadableFile, read_header, read_rows
from horizon.modules.ingestion.tests.xlsx import Formula, workbook

CSV = FileFormat.CSV
XLSX = FileFormat.XLSX


def test_csv_values_stay_text_exactly_as_written() -> None:
    data = b'code,qty,note\n007,3,"a, b"\n008,,x\n'

    table = read_rows(data, CSV, MappingOptions())

    assert read_header(data, CSV) == ("code", "qty", "note")
    assert table.to_pydict() == {"code": ["007", "008"], "qty": ["3", ""], "note": ["a, b", "x"]}


@pytest.mark.parametrize(
    "data",
    [
        "código;qtd\nA;1,5\n".encode(),  # UTF-8, semicolons: the usual Brazilian export
        "﻿código;qtd\nA;1,5\n".encode(),  # with a BOM
        "código;qtd\nA;1,5\n".encode("cp1252"),  # Windows-1252
        "código\tqtd\nA\t1,5\n".encode(),
    ],
)
def test_csv_encodings_and_separators_are_detected(data: bytes) -> None:
    assert read_rows(data, CSV, MappingOptions()).to_pydict() == {"código": ["A"], "qtd": ["1,5"]}


def test_a_csv_row_with_the_wrong_number_of_columns_is_unreadable() -> None:
    with pytest.raises(UnreadableFile):
        read_rows(b"a,b\n1,2,3\n", CSV, MappingOptions())


def test_xlsx_cells_become_text_in_the_mappings_conventions() -> None:
    data = workbook([["code", "qty", "day", "price"], ["007", 3, date(2026, 1, 5), 1234.5], ["B", 2.5, None, 0.25]])

    table = read_rows(data, XLSX, MappingOptions(date_format="%d/%m/%Y", decimal_separator=","))

    assert read_header(data, XLSX) == ("code", "qty", "day", "price")
    assert table.to_pydict() == {
        "code": ["007", "B"],
        "qty": ["3", "2,5"],
        "day": ["05/01/2026", ""],
        "price": ["1234,5", "0,25"],
    }


def test_xlsx_formulas_are_never_evaluated() -> None:
    data = workbook([["total"], [Formula("1+1", 7)]])

    assert read_rows(data, XLSX, MappingOptions()).column("total").to_pylist() == ["7"]  # the saved value, not 2


def test_only_the_first_worksheet_is_read_and_blank_rows_are_skipped() -> None:
    data = workbook([["code", None], ["A"], [], [None, None], ["B"]], extra_sheets=["Notes"])

    assert read_rows(data, XLSX, MappingOptions()).to_pydict() == {"code": ["A", "B"]}


def test_a_spreadsheet_that_expands_too_far_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parsing, "MAX_UNPACKED_BYTES", 1000)
    data = workbook([["code"], *[["A" * 50] for _ in range(100)]])

    with pytest.raises(UnreadableFile, match="expands"):
        read_rows(data, XLSX, MappingOptions())


def test_a_part_that_expands_far_beyond_its_compressed_size_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parsing, "MAX_RATIO", 2)  # repeated text compresses far better than 2x
    data = workbook([["code"], *[["A" * 50] for _ in range(100)]])

    with pytest.raises(UnreadableFile, match="expands"):
        read_rows(data, XLSX, MappingOptions())


@pytest.mark.parametrize("fmt", [CSV, XLSX])
def test_too_many_rows_are_refused(monkeypatch: pytest.MonkeyPatch, fmt: FileFormat) -> None:
    monkeypatch.setattr(parsing, "MAX_ROWS", 2)
    data = b"a\n1\n2\n3\n" if fmt is CSV else workbook([["a"], [1], [2], [3]])

    with pytest.raises(TooManyRows):
        read_rows(data, fmt, MappingOptions())


@pytest.mark.parametrize(
    "data", [b"PK\x03\x04 not really a zip", b"PK\x05\x06" + b"\x00" * 18]
)  # the second: an empty ZIP
def test_bytes_that_are_not_a_spreadsheet_are_unreadable(data: bytes) -> None:
    with pytest.raises(UnreadableFile):
        read_rows(data, XLSX, MappingOptions())


def test_a_zip_that_is_not_a_spreadsheet_is_unreadable() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as package:
        package.writestr("readme.txt", "hello")

    with pytest.raises(UnreadableFile):
        read_rows(buffer.getvalue(), XLSX, MappingOptions())
