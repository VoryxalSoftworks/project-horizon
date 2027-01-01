"""The process that reads one tenant's Parquet file (08-multi-tenancy-and-security §7). `parquet_reader` starts it.

    python -m horizon.modules.ingestion.infrastructure.parquet_process < request.json > answer.json

A Parquet file says itself how large its pages and dictionaries are, and can lie: 15 KB may unpack to 480 MB. So it is
read in a process of its own, with a limit on its memory, no credentials, and one file to read; `parquet_reader` ends
it when it takes too long. A file that crashes the library ends this process and nothing else.

The answer is one JSON object: what was found, or `{"rejection": code}`. An error that is not the file's fault (a full
disk, say) ends the process with a traceback instead, and is worth another attempt.
"""

from __future__ import annotations

import json
import sys
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.canonical.validation import arrow_schema
from horizon.modules.ingestion.domain.errors import InvalidHeader
from horizon.modules.ingestion.domain.mapping import ColumnMapping, normalise_header
from horizon.modules.ingestion.domain.typed import TypedConformer, is_text
from horizon.modules.ingestion.domain.uploads import MAX_ROWS, Rejection

MAX_COLUMNS = 2_000
BATCH_ROWS = 65_536
BUFFER_BYTES = 1024 * 1024  # of a column's compressed bytes: a row group is never held whole
PART_BYTES = 128 * 1024 * 1024  # a staged part is cut at this size too, so that whoever reads one holds little
MASTER_BYTES = 512 * 1024 * 1024  # of a master data file once read: the catalog loads it whole


class Refused(Exception):  # noqa: N818 - an answer, not a failure of this process
    def __init__(self, rejection: Rejection) -> None:
        super().__init__(rejection.value)
        self.rejection = rejection


@contextmanager
def the_file() -> Iterator[None]:
    """Whatever goes wrong inside is the file's fault: it is read here, and nothing is written. But an error with a
    number comes from the operating system, not from the library, and says nothing about the file."""
    try:
        yield
    except (MemoryError, pa.ArrowMemoryError):
        raise Refused(Rejection.LIMITS_EXCEEDED) from None
    except (pa.ArrowException, OSError, ValueError, NotImplementedError, OverflowError) as error:
        if isinstance(error, OSError) and error.errno is not None:
            raise
        encrypted = "decrypt" in str(error).lower()
        raise Refused(Rejection.ENCRYPTED if encrypted else Rejection.UNREADABLE) from None


class Source:
    """The file, opened: its columns under the names that a mapping uses."""

    def __init__(self, path: Path) -> None:
        with the_file():
            self.file = self._open(path)
            self.rows = self.file.metadata.num_rows
            if self.file.metadata.num_columns > MAX_COLUMNS:
                raise Refused(Rejection.UNSUPPORTED_COLUMNS)
            schema = self.file.schema_arrow
            names = [str(name) for name in schema.names]
        if len(names) != self.file.metadata.num_columns or any(pa.types.is_nested(kind) for kind in schema.types):
            raise Refused(Rejection.UNSUPPORTED_COLUMNS)
        if any(unicodedata.category(letter) == "Cc" for name in names for letter in name):
            raise Refused(Rejection.INVALID_HEADER)
        try:
            self.header = normalise_header(names)
        except InvalidHeader:
            raise Refused(Rejection.INVALID_HEADER) from None
        self.most_rows = max(MAX_ROWS, path.stat().st_size)  # real extracts take 3 to 5 bytes a row
        if self.rows > self.most_rows:
            raise Refused(Rejection.TOO_MANY_ROWS)
        self.names = dict(zip(self.header, names, strict=True))
        self.types = dict(zip(self.header, schema.types, strict=True))
        self._path = path

    @staticmethod
    def _open(path: Path, dictionaries: list[str] | None = None) -> pq.ParquetFile:
        return pq.ParquetFile(
            path,
            read_dictionary=dictionaries,  # repeated text is checked once, and not unpacked before that
            buffer_size=BUFFER_BYTES,
            pre_buffer=False,
            coerce_int96_timestamp_unit="us",  # in nanoseconds, the default, the year 3000 turns into 1830
        )

    def check_encryption(self) -> None:
        """Refuses a file with an encrypted column, whose names can still be read. One row of one column at a time:
        asking the library about such a column in any other way ends the process."""
        if self.file.metadata.num_row_groups == 0:
            return
        for name in self.names.values():
            try:
                next(self.file.iter_batches(1, row_groups=[0], columns=[name], use_threads=False), None)
            except (pa.ArrowException, OSError, ValueError, NotImplementedError, MemoryError) as error:
                if "decrypt" in str(error).lower():
                    raise Refused(Rejection.ENCRYPTED) from None
                # Anything else may be in a column that no mapping uses.

    def batches(self, sources: list[str]) -> Iterator[tuple[dict[str, Any], int]]:
        """The columns `sources`, a few rows at a time and in the file's order, and how many rows."""
        names = [self.names[source] for source in sources]
        texts = [name for source, name in zip(sources, names, strict=True) if is_text(self.types[source])]
        with the_file():
            file = self._open(self._path, texts)
            batches = file.iter_batches(BATCH_ROWS, columns=names, use_threads=False)
        rows = 0
        while True:
            with the_file():
                batch = next(batches, None)
            if batch is None:
                return
            rows += batch.num_rows
            if rows > self.most_rows:  # more than its footer said
                raise Refused(Rejection.TOO_MANY_ROWS)
            yield {source: batch.column(name) for source, name in zip(sources, names, strict=True)}, batch.num_rows


def inspect(request: dict[str, Any]) -> dict[str, Any]:
    source = Source(Path(request["path"]))
    source.check_encryption()
    return {"header": source.header, "rows": source.rows}


def stage(request: dict[str, Any]) -> dict[str, Any]:
    """Write the file's rows in the dataset's canonical schema to `directory`, in parts and in the file's order."""
    mapping = ColumnMapping.from_dict(request["mapping"])
    contract = CONTRACTS[mapping.dataset]
    source = Source(Path(request["path"]))
    master = contract.fact is None
    if master and source.rows > MAX_ROWS:
        raise Refused(Rejection.TOO_MANY_ROWS)
    sources = sorted(set(mapping.columns.values()))
    if not set(sources) <= set(source.header):
        raise Refused(Rejection.CHANGED)
    conformer = TypedConformer(mapping, contract)
    if source.rows and (problems := conformer.unusable(source.types, source.rows)):
        return {"problems": [problem.as_dict() for problem in problems], "parts": []}
    parts = _Parts(Path(request["directory"]), arrow_schema(contract), request["part_rows"], request["row_group_rows"])
    for batch, rows in source.batches(sources):
        with the_file():
            table = conformer.add(batch, rows)
        if master and (conformer.rows > MAX_ROWS or parts.bytes > MASTER_BYTES):
            raise Refused(Rejection.TOO_MANY_ROWS if conformer.rows > MAX_ROWS else Rejection.LIMITS_EXCEEDED)
        if table is not None:
            parts.add(table)
    if problems := conformer.problems:
        return {"problems": [problem.as_dict() for problem in problems], "parts": []}
    return {"problems": [], "parts": parts.finish()}


class _Parts:
    """Parts of at most `part_rows` rows and about `PART_BYTES`, named as the lake names them."""

    def __init__(self, directory: Path, schema: pa.Schema, part_rows: int, row_group_rows: int) -> None:
        self.bytes = 0
        self._part_rows = part_rows
        self._row_group_rows = row_group_rows
        self._directory = directory
        self._schema = schema
        self._writer: pq.ParquetWriter | None = None
        self._rows = 0
        self._part_bytes = 0
        self._written: list[dict[str, Any]] = []

    def add(self, table: pa.Table) -> None:
        step = max(1, min(table.num_rows, table.num_rows * PART_BYTES // max(table.nbytes, 1)))
        for start in range(0, table.num_rows, step):
            rows = table.slice(start, step)
            while rows.num_rows:
                if self._rows == self._part_rows or self._part_bytes >= PART_BYTES:
                    self._close()
                now = rows.slice(0, self._part_rows - self._rows)
                rows = rows.slice(now.num_rows)
                self._write(now)

    def _write(self, rows: pa.Table) -> None:
        if self._writer is None:
            path = self._directory / f"part-{len(self._written):05d}.parquet"
            self._writer = pq.ParquetWriter(path, self._schema, compression="zstd")
            self._written.append({"name": path.name, "rows": 0})
        self._writer.write_table(rows, row_group_size=self._row_group_rows)
        self._rows += rows.num_rows
        self._part_bytes += rows.nbytes
        self.bytes += rows.nbytes
        self._written[-1]["rows"] = self._rows

    def _close(self) -> None:
        if self._writer is not None:
            self._writer.close()
        self._writer, self._rows, self._part_bytes = None, 0, 0

    def finish(self) -> list[dict[str, Any]]:
        self._close()
        return self._written


def _limit_memory(allowed: int) -> None:
    """At most `allowed` bytes of address space more than now, and no core dump, which would hold the tenant's data.
    Only development runs elsewhere: Windows has neither limit, and macOS refuses one on the address space."""
    if sys.platform == "win32":
        return
    import resource

    if sys.platform == "linux":
        pages = int(Path("/proc/self/statm").read_text(encoding="ascii").split()[0])
        limit = pages * resource.getpagesize() + allowed
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def main() -> None:
    request = json.load(sys.stdin)
    _limit_memory(int(request["memory"]))
    try:
        answer = {"inspect": inspect, "stage": stage}[request["task"]](request)
    except Refused as refused:
        answer = {"rejection": refused.rejection.value}
    except (MemoryError, pa.ArrowMemoryError):  # while its rows were converted or written
        answer = {"rejection": Rejection.LIMITS_EXCEEDED.value}
    json.dump(answer, sys.stdout)


if __name__ == "__main__":
    main()
