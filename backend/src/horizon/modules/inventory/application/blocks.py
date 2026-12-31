"""Small helpers for the Arrow tables of a purchase calculation, by item and location."""

from __future__ import annotations

from typing import Any

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc

KEYS = ["item_code", "location_code"]


def as_text(rows: pa.Table, names: list[str]) -> pa.Table:
    """These columns as text, whatever ClickHouse and Arrow made of them, so that tables can be joined."""
    for name in names:
        rows = rows.set_column(rows.column_names.index(name), name, rows.column(name).cast(pa.string()))
    return rows


def numbered(rows: pa.Table, name: str) -> pa.Table:
    return rows.append_column(name, pa.array(np.arange(rows.num_rows)))


def span(rows: pa.Table) -> tuple[str, str]:
    items = rows.column("item_code")
    return (items[0].as_py(), items[-1].as_py()) if rows.num_rows else ("", "")


def between(codes: Any, first: str, last: str) -> Any:  # noqa: ANN401 - Arrow arrays
    return pc.and_(pc.greater_equal(codes, pa.scalar(first)), pc.less_equal(codes, pa.scalar(last)))


def number(rows: pa.Table, name: str, absent: float = np.nan) -> npt.NDArray[np.float64]:
    """A column as floats, with `absent` for null."""
    found = np.asarray(rows.column(name).cast(pa.float64()).to_numpy(), dtype=np.float64)  # NaN is null
    return np.where(np.isnan(found), absent, found)


def place_of(codes: Any, among: pa.Array[Any]) -> npt.NDArray[np.int64]:  # noqa: ANN401 - Arrow arrays
    """The place of each code in `among`, or -1."""
    found = pc.fill_null(pc.index_in(codes, value_set=among), -1)
    return np.asarray(found.to_numpy(zero_copy_only=False) if isinstance(found, pa.Array) else found.to_numpy()).astype(
        np.int64
    )
