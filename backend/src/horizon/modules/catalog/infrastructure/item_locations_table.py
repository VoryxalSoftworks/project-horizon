"""`catalog.item_locations`: every version of how a tenant's items are replenished at its locations, under its RLS. Rows
are only inserted: the last version of an item-location counts, and an inactive one means that the last file left it
out. All the versions of a load have one time."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any
from uuid import UUID

import pyarrow as pa
from sqlalchemy import Boolean, Column, DateTime, Float, MetaData, Table, Text, Uuid, func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import ITEM_LOCATIONS
from horizon.core.canonical.validation import arrow_schema
from horizon.modules.catalog.infrastructure.master_tables import BATCH_ROWS, lock_key

metadata = MetaData(schema="catalog")
item_locations = Table(
    "item_locations",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("item_code", Text, primary_key=True),
    Column("location_code", Text, primary_key=True),
    Column("valid_from", DateTime(timezone=True), primary_key=True),
    Column("lead_time_days", Float),
    Column("lead_time_deviation_days", Float),
    Column("review_days", Float),
    Column("minimum_order_quantity", Float),
    Column("lot_multiple", Float),
    Column("source_location_code", Text),
    Column("active", Boolean, nullable=False),
    Column("batch_id", Uuid, nullable=False),
)
_SCHEMA = arrow_schema(ITEM_LOCATIONS)
_KEYS = len(ITEM_LOCATIONS.key)  # the contract's first columns
Row = tuple[Any, ...]  # in the contract's columns

_INSERT = text(
    """
    INSERT INTO catalog.item_locations (tenant_id, item_code, location_code, lead_time_days, lead_time_deviation_days,
        review_days, minimum_order_quantity, lot_multiple, source_location_code, active, valid_from, batch_id)
    SELECT CAST(:tenant_id AS uuid), u.*, CAST(:active AS boolean), CAST(:valid_from AS timestamptz),
        CAST(:batch_id AS uuid)
    FROM unnest(CAST(:item_code AS text[]), CAST(:location_code AS text[]), CAST(:lead_time_days AS double precision[]),
        CAST(:lead_time_deviation_days AS double precision[]), CAST(:review_days AS double precision[]),
        CAST(:minimum_order_quantity AS double precision[]), CAST(:lot_multiple AS double precision[]),
        CAST(:source_location_code AS text[])) AS u
    """
)


async def replace_item_locations(
    connection: AsyncConnection, tenant_id: UUID, rows: pa.Table, *, batch_id: UUID
) -> tuple[int, int]:
    """Add a version of each item-location of `rows` that is new or changed, and an inactive one of each active one
    that is not among them. Call it under `lock_entities`. Returns how many of each."""
    now = (await connection.execute(select(func.clock_timestamp()))).scalar_one()  # after the lock
    changed, missing = await asyncio.to_thread(changes, await _read(connection), rows)
    for versions, active in ((changed, True), (missing, False)):
        for start in range(0, len(versions), BATCH_ROWS):
            columns = zip(*versions[start : start + BATCH_ROWS], strict=True)
            values: dict[str, Any] = {name: list(column) for name, column in zip(_SCHEMA.names, columns, strict=True)}
            same = {"tenant_id": tenant_id, "active": active, "valid_from": now, "batch_id": batch_id}
            await connection.execute(_INSERT, {**values, **same})
    return len(changed), len(missing)


def changes(current: pa.Table, rows: pa.Table) -> tuple[list[Row], list[Row]]:
    """The rows that are not in `current` as they are, and the ones of `current` whose item-location has no row."""
    before, after = _by_key(current), _by_key(rows)
    changed = [row for key, row in after.items() if before.get(key) != row]
    return changed, [row for key, row in before.items() if key not in after]


async def read_item_locations(connection: AsyncConnection, tenant_id: UUID, before: datetime) -> pa.Table:
    """The active item-locations just before `before`, in the contract's shape, by item and location. It waits for a
    load that is running, whose versions may be from before then: so every read as of a time finds the same."""
    lock = text("SELECT pg_advisory_xact_lock_shared(hashtextextended(:key, 0))")
    await connection.execute(lock, {"key": lock_key(tenant_id, ITEM_LOCATIONS.name)})
    return await _read(connection, before)


async def _read(connection: AsyncConnection, before: datetime | None = None) -> pa.Table:
    table = item_locations.c
    versions = select(item_locations).distinct(table.item_code, table.location_code)
    if before is not None:
        versions = versions.where(table.valid_from < before)
    latest = versions.order_by(table.item_code, table.location_code, table.valid_from.desc()).subquery("latest")
    query = select(*(latest.c[name] for name in _SCHEMA.names)).where(latest.c.active)
    result = await connection.stream(query.order_by(latest.c.item_code, latest.c.location_code))
    batches = []
    async for part in result.partitions(BATCH_ROWS):
        columns = zip(*part, strict=True)
        arrays = [pa.array(list(values), field.type) for values, field in zip(columns, _SCHEMA, strict=True)]
        batches.append(pa.RecordBatch.from_arrays(arrays, schema=_SCHEMA))
    return pa.Table.from_batches(batches, schema=_SCHEMA)


def _by_key(table: pa.Table) -> dict[Row, Row]:
    absent = [None] * table.num_rows  # an optional column that the upload left out
    columns = [table.column(name).to_pylist() if name in table.column_names else absent for name in _SCHEMA.names]
    return {row[:_KEYS]: row for row in zip(*columns, strict=True)}
