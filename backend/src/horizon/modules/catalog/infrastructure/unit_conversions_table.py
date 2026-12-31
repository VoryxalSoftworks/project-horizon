"""`catalog.unit_conversions`: every version of a tenant's unit conversions by item (migration b83d5f0a2c71)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

import pyarrow as pa
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import UNIT_CONVERSIONS
from horizon.modules.catalog.infrastructure.master_tables import BATCH_ROWS
from horizon.modules.catalog.infrastructure.versioned_dataset import VersionedDataset

unit_conversions = VersionedDataset(UNIT_CONVERSIONS)

# A placeholder's unit is made up, so it has no factor.
_FACTORS = text(
    """
    WITH latest AS (
        SELECT DISTINCT ON (item_code, from_uom, to_uom) item_code, from_uom, to_uom, factor, active
        FROM catalog.unit_conversions WHERE valid_from < :before
        ORDER BY item_code, from_uom, to_uom, valid_from DESC
    ), found AS (
        SELECT item_code, uom AS unit, 1.0::double precision AS factor, 0 AS choice
        FROM catalog.items WHERE NOT placeholder AND uom = ANY(CAST(:units AS text[]))
        UNION ALL
        SELECT i.item_code, c.to_uom, c.factor, 1
        FROM latest c JOIN catalog.items i ON i.item_code = c.item_code AND i.uom = c.from_uom
        WHERE c.active AND NOT i.placeholder AND c.to_uom = ANY(CAST(:units AS text[]))
        UNION ALL
        SELECT i.item_code, c.from_uom, 1 / c.factor, 2
        FROM latest c JOIN catalog.items i ON i.item_code = c.item_code AND i.uom = c.to_uom
        WHERE c.active AND NOT i.placeholder AND c.from_uom = ANY(CAST(:units AS text[]))
    )
    SELECT DISTINCT ON (item_code, unit) item_code, unit, factor FROM found ORDER BY item_code, unit, choice
    """
)
_UNITS = text(
    """
    SELECT item_code, uom FROM catalog.items
    WHERE NOT placeholder AND item_code = ANY(CAST(:codes AS text[]))
    """
)
_FIELDS: list[pa.Field[pa.DataType]] = [
    pa.field("item_code", pa.string()),
    pa.field("unit", pa.string()),
    pa.field("factor", pa.float64()),
]
_SCHEMA = pa.schema(_FIELDS)


async def read_factors(
    connection: AsyncConnection, tenant_id: UUID, units: Sequence[str], before: datetime
) -> pa.Table:
    await unit_conversions.wait_for_load(connection, tenant_id)
    result = await connection.stream(_FACTORS, {"units": list(units), "before": before})
    batches = []
    async for part in result.partitions(BATCH_ROWS):
        columns = zip(*part, strict=True)
        arrays: list[pa.Array[Any]] = [
            pa.array(list(values), field.type) for values, field in zip(columns, _SCHEMA, strict=True)
        ]
        batches.append(pa.RecordBatch.from_arrays(arrays, schema=_SCHEMA))
    return pa.Table.from_batches(batches, schema=_SCHEMA)


async def read_units(connection: AsyncConnection, codes: Sequence[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for start in range(0, len(codes), BATCH_ROWS):
        rows = await connection.execute(_UNITS, {"codes": list(codes[start : start + BATCH_ROWS])})
        found.update({row.item_code: row.uom for row in rows})
    return found
