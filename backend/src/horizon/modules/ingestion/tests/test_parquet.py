"""Parquet files through the reading process: what a good one becomes, and what a hostile one gets."""

from __future__ import annotations

import asyncio
import base64
import errno
import io
import random
import struct
import sys
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.csv as pacsv
import pyarrow.parquet as pq
import pytest

from horizon.core.canonical.contracts import CONTRACTS, Grain
from horizon.core.canonical.validation import arrow_schema
from horizon.modules.ingestion.domain.conform import conform
from horizon.modules.ingestion.domain.mapping import ColumnMapping, MappingOptions
from horizon.modules.ingestion.domain.uploads import MAX_ROWS, FileFormat, Rejection, sniff
from horizon.modules.ingestion.infrastructure import parquet_reader
from horizon.modules.ingestion.infrastructure.parquet_process import Refused, the_file
from horizon.modules.ingestion.infrastructure.parquet_reader import (
    ParquetRefused,
    ReaderFailed,
    StagedParts,
    inspect_parquet,
    stage_parquet,
)
from horizon.modules.ingestion.infrastructure.parsing import read_rows

MAPPING = ColumnMapping(
    dataset="demand_history",
    columns={"period_start": "Data", "item_code": "Produto", "quantity": "Qtd", "value": "Total"},
    constants={"observation_state": "observed"},
    grain=Grain(frozenset({"item_code"}), "week"),
)
MONDAY = date(2026, 1, 5)
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="the memory limit needs Linux")


def extract(rows: int = 3, **change: Any) -> pa.Table:  # noqa: ANN401
    columns: dict[str, Any] = {
        "Data": pa.array([MONDAY + timedelta(weeks=n % 100) for n in range(rows)]),
        "Produto": pa.array([1000 + n // 100 for n in range(rows)], pa.int32()),
        "Qtd": pa.array([Decimal(n % 7) / 4 for n in range(rows)], pa.decimal128(18, 2)),
        "Total": pa.array([float(n) for n in range(rows)]),
    }
    return pa.table(columns | change)


def written(table: pa.Table, **options: Any) -> bytes:  # noqa: ANN401
    buffer = io.BytesIO()
    pq.write_table(table, buffer, **options)
    return buffer.getvalue()


def saved(directory: Path, data: bytes) -> Path:
    path = directory / "source.parquet"
    path.write_bytes(data)
    return path


def header(directory: Path, data: bytes) -> tuple[str, ...]:
    return asyncio.run(inspect_parquet(saved(directory, data)))


def stage(directory: Path, data: bytes, mapping: ColumnMapping = MAPPING) -> StagedParts:
    return asyncio.run(stage_parquet(saved(directory, data), mapping, directory))


def table_of(staged: StagedParts) -> pa.Table:
    assert not staged.problems
    parts = [pq.read_table(path) for path, _ in staged.parts]
    assert [part.num_rows for part in parts] == [rows for _, rows in staged.parts]
    return pa.concat_tables(parts)


def refusal(read: Callable[[], object]) -> Rejection:
    with pytest.raises(ParquetRefused) as refused:
        read()
    return refused.value.rejection


def test_inspection_records_the_columns(tmp_path: Path) -> None:
    table = extract().rename_columns(["Data", " Produto ", "Qtd.un", "Total"])

    assert header(tmp_path, written(table)) == ("Data", "Produto", "Qtd.un", "Total")
    assert sniff(written(table)) is FileFormat.PARQUET
    assert sniff(b"PAR1,PAR2\n1,2\n") is FileFormat.CSV


def test_typed_columns_become_canonical_types(tmp_path: Path) -> None:
    table = table_of(stage(tmp_path, written(extract(300))))

    assert table.schema.equals(arrow_schema(CONTRACTS["demand_history"]), check_metadata=True)
    assert table.slice(250, 1).to_pylist() == [
        {
            "period_start": MONDAY + timedelta(weeks=50),
            "item_code": "1002",
            "location_code": None,
            "customer_code": None,
            "channel_code": None,
            "demand_type": None,
            "quantity": 1.25,
            "value": 250.0,
            "observation_state": "observed",
        }
    ]


@pytest.mark.parametrize("seed", range(3))
def test_the_same_data_as_csv_and_parquet_stages_the_same_table(seed: int, tmp_path: Path) -> None:
    rng = random.Random(seed)  # noqa: S311 - test data
    rows = 2_000
    maybe: Callable[[Any], Any] = lambda value: None if rng.random() < 0.1 else value  # noqa: E731
    typed = extract(
        rows,
        Produto=pa.array([f" SKU {rng.randrange(50)}" for _ in range(rows)]),
        Qtd=pa.array([maybe(Decimal(rng.randrange(-(10**9), 10**9)) / 100) for _ in range(rows)], pa.decimal128(18, 2)),
        Total=pa.array([maybe(rng.uniform(-1e6, 1e6)) for _ in range(rows)]),
    )
    buffer = io.BytesIO()
    pacsv.write_csv(typed, buffer)

    from_csv = conform(
        read_rows(buffer.getvalue(), FileFormat.CSV, MAPPING.options), MAPPING, CONTRACTS["demand_history"]
    )
    from_parquet = table_of(stage(tmp_path, written(typed, row_group_size=rng.choice([100, 1_999, 5_000]))))

    assert from_parquet.equals(from_csv)


def test_a_value_that_does_not_fit_names_its_row(tmp_path: Path) -> None:
    """Rows are counted over batches of 65,536 rows and row groups of another size."""
    rows = 150_000
    bad = {5, 65_535, 65_536, 100_001}
    codes = [None if n == 70_000 else "A" for n in range(rows)]
    days = [datetime(2026, 1, 5, 12 if n in bad else 0) for n in range(rows)]  # noqa: DTZ001
    data = written(extract(rows, Data=pa.array(days), Produto=pa.array(codes)), row_group_size=40_000)

    staged = stage(tmp_path, data)

    assert staged.parts == ()
    assert staged.problems == ({"rule": "type", "column": "period_start", "rows": 4, "first_rows": sorted(bad)},)
    every = stage(tmp_path, written(extract(rows, Data=pa.array([1.5] * rows))))  # a type that holds no date
    assert every.problems == ({"rule": "type", "column": "period_start", "rows": rows, "first_rows": list(range(10))},)


def test_a_required_column_that_is_empty_names_its_row(tmp_path: Path) -> None:
    data = written(extract(3, Data=pa.array([MONDAY, None, MONDAY])))
    assert stage(tmp_path, data).problems == (
        {"rule": "required", "column": "period_start", "rows": 1, "first_rows": [1]},
    )


def test_text_columns_follow_the_mapping(tmp_path: Path) -> None:
    texts = extract(2, Data=pa.array(["05/01/2026", "12/01/2026"]), Qtd=pa.array(["1.234,5", ""]))
    mapping = ColumnMapping(
        MAPPING.dataset, MAPPING.columns, MAPPING.constants, MappingOptions("%d/%m/%Y", ","), MAPPING.grain
    )
    table = table_of(stage(tmp_path, written(texts), mapping))
    assert table["period_start"].to_pylist() == [MONDAY, MONDAY + timedelta(weeks=1)]
    assert table["quantity"].to_pylist() == [1234.5, None]


def test_columns_that_no_mapping_uses_are_not_read(tmp_path: Path) -> None:
    odd = {
        "versao": pa.array([b"\x00\xff"] * 3),
        "hora": pa.array([1, 2, 3], pa.time32("s")),
        "sim": pa.array([True] * 3),
    }
    data = written(extract(3, **odd))
    assert header(tmp_path, data)[-3:] == ("versao", "hora", "sim")
    assert table_of(stage(tmp_path, data)).num_rows == 3
    mapping = ColumnMapping("demand_history", {**MAPPING.columns, "item_code": "versao"}, MAPPING.constants)
    assert stage(tmp_path, data, mapping).problems[0]["column"] == "item_code"


def test_an_empty_file_has_no_parts(tmp_path: Path) -> None:
    assert stage(tmp_path, written(extract(0))) == StagedParts((), ())


def encrypted(*, plaintext_footer: bool) -> bytes:
    import pyarrow.parquet.encryption as pe

    class Kms(pe.KmsClient):
        def __init__(self, _: object) -> None:
            super().__init__()

        def wrap_key(self, key_bytes: bytes, _: str) -> bytes:  # type: ignore[override]
            return base64.b64encode(key_bytes)

        def unwrap_key(self, wrapped_key: bytes, _: str) -> bytes:  # type: ignore[override]
            return base64.b64decode(wrapped_key)

    keys = pe.EncryptionConfiguration(footer_key="k", column_keys={"k": ["Total"]}, plaintext_footer=plaintext_footer)
    properties = pe.CryptoFactory(Kms).file_encryption_properties(pe.KmsConnectionConfig(), keys)
    buffer, table = io.BytesIO(), extract()
    with pq.ParquetWriter(buffer, table.schema, encryption_properties=properties) as writer:
        writer.write_table(table)
    return buffer.getvalue()


def _with_footer_length(length: int) -> bytes:
    data = written(extract())
    return data[:-8] + struct.pack("<I", length) + data[-4:]


HOSTILE: dict[str, tuple[Callable[[], bytes], Rejection]] = {
    "truncated": (lambda: written(extract())[:-20], Rejection.UNREADABLE),
    "tiny": (lambda: b"PAR1\x00PAR1", Rejection.UNREADABLE),
    "a footer longer than the file": (lambda: _with_footer_length(2**31), Rejection.UNREADABLE),
    "a damaged footer": (lambda: written(extract())[:-60] + bytes(20) + written(extract())[-40:], Rejection.UNREADABLE),
    "an encrypted footer": (lambda: encrypted(plaintext_footer=False), Rejection.ENCRYPTED),
    "an encrypted column": (lambda: encrypted(plaintext_footer=True), Rejection.ENCRYPTED),
    "a list": (lambda: written(extract(3, L=pa.array([[1], [2], []]))), Rejection.UNSUPPORTED_COLUMNS),
    "a struct": (lambda: written(extract(3, S=pa.array([{"x": 1}] * 3))), Rejection.UNSUPPORTED_COLUMNS),
    "thousands of columns": (
        lambda: written(pa.table({f"c{n}": [1] for n in range(2_001)})),
        Rejection.UNSUPPORTED_COLUMNS,
    ),
    "the same name twice": (
        lambda: written(pa.Table.from_arrays([pa.array([1])] * 2, names=["a", "A "])),
        Rejection.INVALID_HEADER,
    ),
    "a name with NUL": (lambda: written(pa.table({"a\x00b": [1]})), Rejection.INVALID_HEADER),
    "a name that is not UTF-8": (
        lambda: written(pa.table({"QZXW": [1]}), store_schema=False).replace(b"QZXW", b"\xff\xfe\xff\xfe"),
        Rejection.UNREADABLE,
    ),
    "more rows than bytes": (
        lambda: written(pa.table({"q": pa.repeat(1.0, 3_000_000)})),
        Rejection.TOO_MANY_ROWS,
    ),
}


@pytest.mark.parametrize("case", HOSTILE)
def test_hostile_files_are_refused_with_their_code(case: str, tmp_path: Path) -> None:
    make, code = HOSTILE[case]
    assert refusal(lambda: header(tmp_path, make())) is code


def test_a_footer_too_long_to_parse_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parquet_reader, "MAX_FOOTER_BYTES", 100)
    assert refusal(lambda: header(tmp_path, written(extract()))) is Rejection.LIMITS_EXCEEDED


def test_damaged_pages_end_as_an_answer(tmp_path: Path) -> None:
    """The names can be read, the rows cannot."""
    data = bytearray(written(extract(1_000), compression="zstd"))
    data[4:300] = bytes(296)
    assert refusal(lambda: stage(tmp_path, bytes(data))) is Rejection.UNREADABLE


def test_a_long_text_in_every_row_is_a_problem_with_its_rows(tmp_path: Path) -> None:
    words = pa.DictionaryArray.from_arrays(pa.repeat(pa.scalar(0, pa.int32()), 100_000), pa.array(["x" * 1_000_000]))
    table = extract(100_000, Produto=words)
    data = written(table, dictionary_pagesize_limit=10_000_000, write_statistics=False, store_schema=False)

    problems = stage(tmp_path, data).problems

    assert problems == ({"rule": "type", "column": "item_code", "rows": 100_000, "first_rows": list(range(10))},)


@linux_only
def test_the_reader_stops_at_its_memory_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page of 160 MB in a file of a few kilobytes."""
    monkeypatch.setattr(parquet_reader, "MEMORY", 64 * 1024 * 1024)
    table = extract(4, Produto=pa.array(["x" * 40_000_000] * 4))
    data = written(table, use_dictionary=False, compression="zstd", write_statistics=False, data_page_size=2**30)
    assert len(data) < 100_000
    assert refusal(lambda: stage(tmp_path, data)) is Rejection.LIMITS_EXCEEDED


@linux_only
def test_an_ordinary_file_fits_the_memory_limit_whatever_its_row_groups(tmp_path: Path) -> None:
    data = written(extract(1_500_000), row_group_size=1_500_000)
    assert table_of(stage(tmp_path, data)).num_rows == 1_500_000


def test_the_reader_stops_at_its_time_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parquet_reader, "INSPECT_SECONDS", 0.01)
    assert refusal(lambda: header(tmp_path, written(extract()))) is Rejection.LIMITS_EXCEEDED


def test_a_failure_that_is_not_the_files_is_raised(tmp_path: Path) -> None:
    path = saved(tmp_path, written(extract()))
    with pytest.raises(ReaderFailed, match="FileNotFoundError|OSError"):
        asyncio.run(stage_parquet(path, MAPPING, tmp_path / "missing"))


def test_the_reader_gets_nothing_of_the_workers_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_PG_PASSWORD", "not-a-secret")
    assert not any(name.startswith(("HORIZON", "AWS")) for name in parquet_reader._environment())


def test_more_rows_than_a_file_may_have_are_staged(tmp_path: Path) -> None:
    """The limit of CSV and XLSX files does not apply to an extract, but to master data it does."""
    rows = MAX_ROWS + 50_000
    amounts = random.Random(1).randbytes(rows)  # noqa: S311 - test data, not smaller than a byte a row
    quantities = pa.Array.from_buffers(pa.uint8(), rows, [None, pa.py_buffer(amounts)])
    table = pa.table(
        {"Data": pa.repeat(pa.scalar(MONDAY), rows), "Produto": pa.array(range(rows), pa.int32()), "Qtd": quantities}
    )
    data = written(table, compression="zstd")
    mapping = ColumnMapping(
        "demand_history",
        {"period_start": "Data", "item_code": "Produto", "quantity": "Qtd"},
        MAPPING.constants,
        grain=MAPPING.grain,
    )

    staged = stage(tmp_path, data, mapping)

    assert not staged.problems and sum(count for _, count in staged.parts) == rows
    channels = ColumnMapping("channels", {"channel_code": "Produto"}, {"name": "x"})
    assert refusal(lambda: stage(tmp_path, data, channels)) is Rejection.TOO_MANY_ROWS


def test_an_error_of_the_disk_is_not_the_files() -> None:
    with pytest.raises(OSError, match="disk"), the_file():
        raise OSError(errno.EIO, "disk")
    with pytest.raises(Refused, match="unreadable"), the_file():
        raise OSError("Couldn't deserialize thrift")


def test_parts_are_cut_by_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parquet_reader, "PART_ROWS", 70_000)
    staged = stage(tmp_path, written(extract(150_000)))
    assert [rows for _, rows in staged.parts] == [70_000, 70_000, 10_000]
    assert table_of(staged)["value"].to_pylist() == [float(n) for n in range(150_000)]
