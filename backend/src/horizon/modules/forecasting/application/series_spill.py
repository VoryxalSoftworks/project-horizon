"""Rows of any order, put in blocks of series through a file on the worker's disk (issue #478).

A snapshot's files hold a month each, in no order of series, and an export takes the history of a few series at a time.
Each table that is added is sorted by its series' codes and cut at the limits of the blocks. The pieces are written one
after the other, compressed, and a block reads its own. Memory holds one table while they are written and one block
while they are read, with a number per piece."""

from __future__ import annotations

import io
from bisect import bisect_left
from collections.abc import Sequence
from typing import IO, Any, cast

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc

type Codes = tuple[str, ...]  # of a series, by the keys of its grain


class SeriesSpill:
    """`starts` are the codes of the first series of each block, in order. They cut the whole range of codes, so every
    row is in one block: the first one also has what comes before it, and the last one all that follows."""

    def __init__(self, file: IO[bytes], keys: Sequence[str], starts: Sequence[Codes]) -> None:
        self._file, self._keys = cast("io.IOBase", file), list(keys)
        self._cuts = starts[1:]
        self._pieces: list[list[int]] = [[] for _ in range(max(len(starts), 1))]  # of each block, by their place
        self._written = 0
        self._writer: pa.RecordBatchFileWriter | None = None
        self._reader: pa.RecordBatchFileReader | None = None

    def add(self, rows: pa.Table) -> None:
        """Every table has the same columns."""
        if rows.num_rows == 0:
            return
        order = np.lexsort([_ranks(rows.column(key)) for key in reversed(self._keys)])  # the last one counts most
        (batch,) = rows.take(order).combine_chunks().to_batches()
        codes = [batch.column(key) for key in self._keys]

        def at(row: int) -> list[tuple[bool, str]]:  # a null comes before every text, as in `_ranks`
            found = [column[row].as_py() for column in codes]
            return [(code is not None, code or "") for code in found]

        limits = [[(True, code) for code in cut] for cut in self._cuts]
        cuts = [0, *(bisect_left(range(batch.num_rows), limit, key=at) for limit in limits), batch.num_rows]
        if self._writer is None:
            options = pa.ipc.IpcWriteOptions(compression="lz4")
            self._writer = pa.ipc.new_file(self._file, batch.schema, options=options)
        for block, (first, end) in enumerate(zip(cuts, cuts[1:], strict=False)):
            if end > first:
                self._writer.write_batch(batch.slice(first, end - first))
                self._pieces[block].append(self._written)
                self._written += 1

    def finish(self) -> None:
        """No more rows: the blocks can be read."""
        if self._writer is not None:
            self._writer.close()
            self._reader = pa.ipc.open_file(self._file)

    def read(self, block: int) -> pa.Table | None:
        """The rows of the block; None when it has none."""
        if self._reader is None or not self._pieces[block]:
            return None
        return pa.Table.from_batches([self._reader.get_batch(piece) for piece in self._pieces[block]])


def _ranks(column: pa.ChunkedArray[pa.Scalar[pa.DataType]]) -> npt.NDArray[np.int32]:
    """The place of each value among the different ones, by its bytes, and -1 for a null. Sorting these takes a seventh
    of the time that the texts take."""
    encoded = cast("pa.DictionaryArray[Any, Any]", pc.dictionary_encode(pa.concat_arrays(column.chunks)))
    order = np.asarray(pc.sort_indices(encoded.dictionary))
    ranks = np.empty(len(order) + 1, dtype=np.int32)
    ranks[order] = np.arange(len(order), dtype=np.int32)
    ranks[-1] = -1  # where a null's index, -1, points to
    return np.asarray(ranks[np.asarray(encoded.indices.fill_null(-1))])
