"""What every load of lake Parquet into ClickHouse shares (02-data-platform §4): the names of a series, inserts that
are whole or absent, and the queue that loads run on.

A load sends a Parquet part as it is, as one insert of one block, with the part's SHA-256 in each row (`source`). The
part is then in ClickHouse whole or not at all, and counting the rows of each source says which parts are there.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import timedelta

import pyarrow as pa

from horizon.core.errors import HorizonError
from horizon.core.lake import TablePart
from horizon.core.lake_files import LakeFile

# The queue whose workers hold ClickHouse, and the bounds of one load on it.
PROJECTION_TASK_QUEUE = "horizon-projection-load"
LOAD_ATTEMPT = timedelta(minutes=30)
LOAD_WINDOW = timedelta(hours=1)  # waiting for a load worker and for the tenant's earlier load included
LOAD_HEARTBEAT_TIMEOUT = timedelta(minutes=2)
BEAT_EVERY_SECONDS = 30.0  # well inside the heartbeat timeout

KEYS = ("item_code", "location_code", "customer_code", "channel_code", "demand_type")  # a grain's keys, at most
COLUMNS = ", ".join(KEYS)
KEY_VALUES = ", ".join(f"ifNull(`{key}`, '')" for key in KEYS)
SERIES_ID = f"cityHash64({KEY_VALUES})"
TENANT = "toUUID(getSetting('SQL_tenant_id'))"  # the inserting user's own tenant: nothing else is accepted

_COLUMN = re.compile(r"[a-z_][a-z0-9_.]{0,62}")
_TYPES = {
    pa.string(): "String",
    pa.large_string(): "String",
    pa.date32(): "Date32",
    pa.int32(): "Int32",
    pa.int64(): "Int64",
    pa.float64(): "Float64",
}


class ProjectionMismatch(HorizonError):
    """ClickHouse holds another number of rows than the lake: rows were lost or sent twice."""

    code = "projection_mismatch"
    status = 409
    title = "Projection does not match the lake"


def complete(counted: Mapping[str, int], expected: Mapping[str, int], what: str) -> set[str]:
    """The sources already loaded whole. Inserts are single blocks, so a source is all there or absent: another
    count means rows were lost or sent twice, which a load cannot repair."""
    if any(source not in expected or rows != expected[source] for source, rows in counted.items()):
        raise ProjectionMismatch(f"{what}: ClickHouse holds rows the lake does not list")
    return set(counted)


def one_block(part: TablePart | LakeFile, token: str) -> dict[str, str | int]:
    """Settings that make the insert of `part` one block, so one ClickHouse part, atomic: one thread, and
    squashing that ends only with the data. Its deduplication token then names the whole part."""
    rows = part.rows + 1
    return {
        "insert_deduplication_token": token,
        "max_insert_threads": 1,
        "max_insert_block_size": rows,
        "min_insert_block_size_rows": rows,
        "min_insert_block_size_bytes": 0,
    }


def structure(schema: pa.Schema) -> str:
    """The `input()` structure of a Parquet file, from its schema. Column names are checked, never quoted from
    the file as they are: the structure is part of the SQL."""
    columns = []
    for column in schema:
        if not _COLUMN.fullmatch(column.name) or column.type not in _TYPES:
            raise ProjectionMismatch(f"a lake part has a column ClickHouse cannot load ({column.type})")
        kind = _TYPES[column.type]
        columns.append(f"`{column.name}` {f'Nullable({kind})' if column.nullable else kind}")
    return ", ".join(columns)
