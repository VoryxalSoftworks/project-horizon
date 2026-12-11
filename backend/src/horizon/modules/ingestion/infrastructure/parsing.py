"""Read a tenant's CSV or XLSX file into text columns, without trusting it (08-multi-tenancy-and-security §8).

- Every value is read as text: nothing is inferred, so "007" stays "007". Typed XLSX cells (numbers, dates)
  are written as text the way the mapping's options read them back.
- XLSX formulas are never evaluated: the reader takes the value the spreadsheet saved with the file. Only
  the first worksheet is read. A package whose parts declare more than `MAX_UNPACKED_BYTES`, or a part that
  declares more than `MAX_RATIO` times its compressed size, is refused before parsing. Sizes come from the
  ZIP's own directory, which a crafted file can understate: the parsing pod's memory limit is the backstop
  (08-multi-tenancy-and-security §8).
- CSV may be UTF-8 (with or without a BOM) or Windows-1252, separated by `,`, `;` or a tab, whichever the
  header uses most.
"""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta

import pyarrow as pa
import pyarrow.csv as pacsv
from python_calamine import CalamineError, CalamineWorkbook, SheetTypeEnum

from horizon.modules.ingestion.domain.errors import IngestionError
from horizon.modules.ingestion.domain.mapping import MappingOptions
from horizon.modules.ingestion.domain.uploads import MAX_ROWS, FileFormat

MAX_UNPACKED_BYTES = 512 * 1024 * 1024
MAX_RATIO = 200  # spreadsheet XML compresses about 10-30x; far beyond that is a ZIP bomb
_DELIMITERS = (",", ";", "\t")
_BLOCK = 16 * 1024 * 1024


class UnreadableFile(IngestionError):
    """The bytes are not a readable file of the type they claim to be."""

    code = "unreadable_file"
    status = 422
    title = "Unreadable file"


class TooManyRows(IngestionError):
    code = "too_many_rows"
    status = 422
    title = "Too many rows"


def read_header(data: bytes, fmt: FileFormat) -> tuple[str, ...]:
    """The file's first row, as written (not yet trimmed or checked)."""
    if fmt is FileFormat.CSV:
        text, delimiter = _decoded(data)
        return _csv_header(text, delimiter)
    rows = _sheet_rows(data)
    return _xlsx_header(rows[0]) if rows else ()


def read_rows(data: bytes, fmt: FileFormat, options: MappingOptions) -> pa.Table:
    """Every data row as text columns named by the header, as written. Raises `TooManyRows` beyond
    `MAX_ROWS` and `UnreadableFile` when the bytes do not parse."""
    if fmt is FileFormat.CSV:
        table = _read_csv(data)
    else:
        table = _read_xlsx(data, options)
    if table.num_rows > MAX_ROWS:
        raise TooManyRows(f"files hold at most {MAX_ROWS} rows")
    return table


def _decoded(data: bytes) -> tuple[str, str]:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        first_line = text.split("\n", 1)[0]
        delimiter = max(_DELIMITERS, key=first_line.count)
        return text, delimiter
    raise UnreadableFile("the file is neither UTF-8 nor Windows-1252 text")


def _csv_header(text: str, delimiter: str) -> tuple[str, ...]:
    try:
        return tuple(next(csv.reader(io.StringIO(text), delimiter=delimiter), []))
    except csv.Error:
        raise UnreadableFile("the header row is not valid CSV") from None


def _read_csv(data: bytes) -> pa.Table:
    text, delimiter = _decoded(data)
    header = _csv_header(text, delimiter)
    names = [f"c{i}" for i in range(len(header))]
    try:
        table = pacsv.read_csv(
            io.BytesIO(text.encode("utf-8")),
            read_options=pacsv.ReadOptions(column_names=names, skip_rows=1, block_size=_BLOCK),
            parse_options=pacsv.ParseOptions(delimiter=delimiter, newlines_in_values=True),
            convert_options=pacsv.ConvertOptions(
                column_types=dict.fromkeys(names, pa.string()),
                strings_can_be_null=False,
                quoted_strings_can_be_null=False,
            ),
        )
    except pa.ArrowInvalid:
        raise UnreadableFile("a row is not valid CSV or has the wrong number of columns") from None
    return table.rename_columns(list(header))


def _sheet_rows(data: bytes) -> Sequence[Sequence[object]]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            parts = package.infolist()
            if sum(info.file_size for info in parts) > MAX_UNPACKED_BYTES or any(
                info.file_size > MAX_RATIO * max(info.compress_size, 1) for info in parts
            ):
                raise UnreadableFile("the spreadsheet expands to more than allowed")
        workbook = CalamineWorkbook.from_filelike(io.BytesIO(data))
        sheets = [m for m in workbook.sheets_metadata if m.typ == SheetTypeEnum.WorkSheet]
        if not sheets:
            raise UnreadableFile("the spreadsheet has no worksheet")
        sheet = workbook.get_sheet_by_name(sheets[0].name)
        if sheet.height > MAX_ROWS + 1:
            raise TooManyRows(f"files hold at most {MAX_ROWS} rows")
        rows: Sequence[Sequence[object]] = sheet.to_python(skip_empty_area=False)
    except (zipfile.BadZipFile, CalamineError, ValueError) as error:  # ValueError: calamine's parse errors
        raise UnreadableFile("the file is not a readable XLSX spreadsheet") from error
    return rows


def _xlsx_header(row: Sequence[object]) -> tuple[str, ...]:
    names = [_text(cell, MappingOptions()) for cell in row]
    while names and not names[-1].strip():  # trailing empty cells widen the sheet, not the header
        names.pop()
    return tuple(names)


def _read_xlsx(data: bytes, options: MappingOptions) -> pa.Table:
    rows = _sheet_rows(data)
    if not rows:
        return pa.table({})
    header = _xlsx_header(rows[0])
    body = [row for row in rows[1:] if any(_text(cell, options).strip() for cell in row)]
    columns = [
        pa.array([_text(row[i], options) if i < len(row) else "" for row in body], pa.string())
        for i in range(len(header))
    ]
    return pa.Table.from_arrays(columns, names=list(header))


def _text(cell: object, options: MappingOptions) -> str:
    """A cell as the text a person would have typed, in the mapping's date and decimal conventions."""
    if cell is None or isinstance(cell, str):
        return cell or ""
    if isinstance(cell, bool):
        return "true" if cell else "false"
    if isinstance(cell, datetime):
        return cell.strftime(options.date_format) if cell.time() == time() else cell.isoformat()
    if isinstance(cell, date):
        return cell.strftime(options.date_format)
    if isinstance(cell, float):
        text = str(int(cell)) if cell.is_integer() and abs(cell) < 2**53 else repr(cell)
        return text.replace(".", options.decimal_separator)
    if isinstance(cell, int):
        return str(cell)
    if isinstance(cell, (time, timedelta)):
        return str(cell)
    return str(cell)
