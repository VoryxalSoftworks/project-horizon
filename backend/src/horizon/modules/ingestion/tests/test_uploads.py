"""What uploads accept, judged from the bytes and never from the name."""

import pytest

from horizon.modules.ingestion.domain.errors import InvalidParts, UnsupportedFile
from horizon.modules.ingestion.domain.uploads import (
    FileFormat,
    check_upload,
    format_of,
    part_count,
    part_length,
    sniff,
    stored_name,
)
from horizon.modules.ingestion.tests.xlsx import workbook

MB = 1024 * 1024


def test_csv_and_xlsx_are_the_accepted_types() -> None:
    assert format_of("text/csv") is FileFormat.CSV
    assert format_of("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet") is FileFormat.XLSX
    for other in ("application/pdf", "application/vnd.ms-excel", "text/html", ""):
        with pytest.raises(UnsupportedFile):
            format_of(other)


def test_the_stored_name_never_comes_from_the_tenant() -> None:
    assert stored_name(FileFormat.CSV) == "source.csv"
    assert stored_name(FileFormat.XLSX) == "source.xlsx"


@pytest.mark.parametrize(
    ("filename", "size"), [("", 1), ("a\x00.csv", 1), ("x" * 256, 1), ("ok.csv", 0), ("ok.csv", 50 * MB + 1)]
)
def test_names_and_sizes_are_checked(filename: str, size: int) -> None:
    with pytest.raises(UnsupportedFile):
        check_upload(filename, size, 50 * MB)


def test_a_good_name_is_kept_trimmed() -> None:
    assert check_upload("  Vendas Janeiro.csv ", 10, 50 * MB) == "Vendas Janeiro.csv"


@pytest.mark.parametrize(
    ("head", "expected"),
    [
        (b"a,b\n1,2\n", FileFormat.CSV),
        ("código;qtd\n".encode("cp1252"), FileFormat.CSV),
        ("código".encode()[:-1], FileFormat.CSV),  # a UTF-8 character cut at the sniff boundary
        # Named: the bytes hold the time, and tests in several processes (`pytest -n`) need the same names in each.
        pytest.param(workbook([["a"]])[:64], FileFormat.XLSX, id="xlsx"),
        (b"%PDF-1.7\n\x00\x01", None),
        (b"\x00\x00\x00", None),
        (b"", None),
        (b"MZ\x90\x00", None),  # an executable
    ],
)
def test_the_type_is_sniffed_from_the_bytes(head: bytes, expected: FileFormat | None) -> None:
    assert sniff(head) is expected


def test_the_parts_of_a_file_add_up_to_its_size() -> None:
    for size in (1, 9, 10, 11, 25):
        count = part_count(size, 10)
        assert sum(part_length(size, 10, number) for number in range(1, count + 1)) == size
        for number in (0, count + 1):
            with pytest.raises(InvalidParts):
                part_length(size, 10, number)
