"""Pieces of a table too large to hold: its rows spread over files on disk, so that rows that belong together are read
back together (02-data-platform §2.3).

A piece is a number. Each table added is sorted by piece, stable, and what each piece gets is appended to its file as
one compressed Arrow stream: no file stays open, however many pieces there are. A piece keeps the order its rows came
in."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.lake import PART_ROWS, TableManifest
from horizon.modules.ingestion.domain.uploads import MAX_ROWS

ROW = "__row"  # the column with each row's number in the whole table
PIECE_ROWS = 500_000  # rows a piece has on average, at most, up to MAX_PIECES pieces
MAX_PIECES = 1024
MAX_PIECE_ROWS = 4_000_000  # checking takes about 250 bytes a row: 1 GB
MAX_PIECE_BYTES = 512 * 1024 * 1024
_OPTIONS = pa.ipc.IpcWriteOptions(compression="lz4")


def is_large(manifest: TableManifest) -> bool:
    """Whether a staged fact table is worked on in pieces. Parts are cut by rows and by bytes, so a table with few rows
    of long texts has many parts too."""
    return manifest.rows > MAX_ROWS or len(manifest.parts) > -(-MAX_ROWS // PART_ROWS)


def piece_count(manifest: TableManifest) -> int:
    """How many pieces to spread a table over: a power of two."""
    wanted = max(-(-manifest.rows // PIECE_ROWS), len(manifest.parts), 1)
    return min(1 << (wanted - 1).bit_length(), MAX_PIECES)


def pieces_by_key(table: pa.Table, keys: Sequence[str], count: int) -> Any:  # noqa: ANN401 - a pyarrow int64 array
    """The piece of each row, of `count`, a power of two: the same for equal keys. Python's hash of a text is keyed by a
    random number of this process, so a file cannot be made to fill one piece."""
    mask = count - 1
    total: Any = pa.repeat(pa.scalar(0, pa.int64()), table.num_rows)
    for key in keys:
        encoded: Any = table.column(key).combine_chunks().dictionary_encode()
        hashes = pa.array([hash((key, word)) & mask for word in encoded.dictionary.to_pylist()], pa.int64())
        of_rows: Any = pc.take(hashes, encoded.indices)
        total = _plus(total, pc.fill_null(of_rows, hash((key, "")) & mask))
    masked: Any = pa.scalar(mask, pa.int64())
    return pc.bit_wise_and(total, masked)


def _plus(one: Any, other: Any) -> Any:  # noqa: ANN401 - pyarrow arrays
    return pc.add(one, other)


class Spill:
    """The pieces, one file each in `directory`, which the caller removes."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._rows: dict[int, int] = {}
        self._bytes: dict[int, int] = {}

    def add(self, pieces: Any, table: pa.Table) -> None:  # noqa: ANN401 - a pyarrow int64 array
        """Append each row of `table` to its piece."""
        if table.num_rows == 0:
            return
        order = pc.sort_indices(pieces)  # stable
        ordered = table.take(order)
        runs = pc.run_end_encode(pc.take(pieces, order))  # type: ignore[attr-defined]  # not in the stubs
        start = 0
        for piece, end in zip(runs.values.to_pylist(), runs.run_ends.to_pylist(), strict=True):
            rows = ordered.slice(start, end - start)
            with self._path(piece).open("ab") as file, pa.ipc.new_stream(file, rows.schema, options=_OPTIONS) as out:
                out.write_table(rows)
            self._rows[piece] = self._rows.get(piece, 0) + rows.num_rows
            self._bytes[piece] = self._bytes.get(piece, 0) + rows.nbytes
            start = end

    @property
    def pieces(self) -> list[int]:
        """The pieces that have rows, in order."""
        return sorted(self._rows)

    def rows(self, piece: int) -> int:
        return self._rows[piece]

    def is_too_large(self, piece: int) -> bool:
        return self._rows[piece] > MAX_PIECE_ROWS or self._bytes[piece] > MAX_PIECE_BYTES

    def read(self, piece: int) -> pa.Table:
        """The rows of a piece, in the order they were added."""
        tables = []
        with pa.OSFile(str(self._path(piece)), "rb") as file:
            while file.tell() < file.size():
                with pa.ipc.open_stream(file) as stream:
                    tables.append(stream.read_all())
        return pa.concat_tables(tables)

    def take(self, piece: int) -> pa.Table:
        """`read`, and remove the piece from the disk."""
        table = self.read(piece)
        self._path(piece).unlink()
        return table

    def _path(self, piece: int) -> Path:
        return self._directory / f"{piece}.arrows"
