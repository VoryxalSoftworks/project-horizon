"""Master datasets kept as one table of versions, under the tenant's RLS: `catalog.item_locations` and
`catalog.unit_conversions`. Rows are only inserted: the last version of a key counts, and an inactive one means that
the last file left it out. All the versions of a load have one time."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any
from uuid import UUID

import pyarrow as pa
from sqlalchemy import Boolean, Column, DateTime, Float, MetaData, Table, Text, Uuid, func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import DatasetContract
from horizon.core.canonical.validation import arrow_schema
from horizon.modules.catalog.infrastructure.master_tables import BATCH_ROWS, lock_key

Row = tuple[Any, ...]  # in the contract's columns
_metadata = MetaData(schema="catalog")
_TYPES: dict[str, tuple[Any, str]] = {"string": (Text, "text"), "float64": (Float, "double precision")}


class VersionedDataset:
    """The table of a dataset whose first columns are its key, named as the dataset."""

    def __init__(self, contract: DatasetContract) -> None:
        self.name = contract.name
        self._schema = arrow_schema(contract)
        self._keys = contract.names[: len(contract.key)]
        self.table = Table(
            contract.name,
            _metadata,
            Column("tenant_id", Uuid, primary_key=True),
            *(Column(one.name, _TYPES[one.type][0], primary_key=one.name in self._keys) for one in contract.columns),
            Column("valid_from", DateTime(timezone=True), primary_key=True),
            Column("active", Boolean, nullable=False),
            Column("batch_id", Uuid, nullable=False),
        )
        arrays = ", ".join(f"CAST(:{one.name} AS {_TYPES[one.type][1]}[])" for one in contract.columns)
        self._insert = text(
            f"INSERT INTO catalog.{contract.name} "  # noqa: S608 - a contract's names
            f"(tenant_id, {', '.join(contract.names)}, active, valid_from, batch_id) "
            "SELECT CAST(:tenant_id AS uuid), u.*, CAST(:active AS boolean), CAST(:valid_from AS timestamptz), "
            f"CAST(:batch_id AS uuid) FROM unnest({arrays}) AS u"
        )

    async def replace(
        self, connection: AsyncConnection, tenant_id: UUID, rows: pa.Table, *, batch_id: UUID
    ) -> tuple[int, int]:
        """Add a version of each row that is new or changed, and an inactive one of each active key that is not among
        `rows`. Call it under `lock_entities`. Returns how many of each."""
        now = (await connection.execute(select(func.clock_timestamp()))).scalar_one()  # after the lock
        changed, missing = await asyncio.to_thread(self._changes, await self._read(connection), rows)
        for versions, active in ((changed, True), (missing, False)):
            for start in range(0, len(versions), BATCH_ROWS):
                columns = zip(*versions[start : start + BATCH_ROWS], strict=True)
                values = {name: list(column) for name, column in zip(self._schema.names, columns, strict=True)}
                same = {"tenant_id": tenant_id, "active": active, "valid_from": now, "batch_id": batch_id}
                await connection.execute(self._insert, {**values, **same})
        return len(changed), len(missing)

    async def wait_for_load(self, connection: AsyncConnection, tenant_id: UUID) -> None:
        """Until the load that is running ends: its versions may be from before now. So every read as of a time finds
        the same."""
        lock = text("SELECT pg_advisory_xact_lock_shared(hashtextextended(:key, 0))")
        await connection.execute(lock, {"key": lock_key(tenant_id, self.name)})

    async def read(self, connection: AsyncConnection, tenant_id: UUID, before: datetime) -> pa.Table:
        """The active rows just before `before`, in the contract's shape, by key."""
        await self.wait_for_load(connection, tenant_id)
        return await self._read(connection, before)

    async def _read(self, connection: AsyncConnection, before: datetime | None = None) -> pa.Table:
        table = self.table.c
        keys = [table[name] for name in self._keys]
        versions = select(self.table).distinct(*keys)
        if before is not None:
            versions = versions.where(table.valid_from < before)
        latest = versions.order_by(*keys, table.valid_from.desc()).subquery("latest")
        query = select(*(latest.c[name] for name in self._schema.names)).where(latest.c.active)
        result = await connection.stream(query.order_by(*(latest.c[name] for name in self._keys)))
        batches = []
        async for part in result.partitions(BATCH_ROWS):
            columns = zip(*part, strict=True)
            arrays = [pa.array(list(values), field.type) for values, field in zip(columns, self._schema, strict=True)]
            batches.append(pa.RecordBatch.from_arrays(arrays, schema=self._schema))
        return pa.Table.from_batches(batches, schema=self._schema)

    def _changes(self, current: pa.Table, rows: pa.Table) -> tuple[list[Row], list[Row]]:
        """The rows that are not in `current` as they are, and the ones of `current` whose key has no row."""
        before, after = self._by_key(current), self._by_key(rows)
        changed = [row for key, row in after.items() if before.get(key) != row]
        return changed, [row for key, row in before.items() if key not in after]

    def _by_key(self, table: pa.Table) -> dict[Row, Row]:
        absent = [None] * table.num_rows  # an optional column that the upload left out
        columns = [
            table.column(name).to_pylist() if name in table.column_names else absent for name in self._schema.names
        ]
        return {row[: len(self._keys)]: row for row in zip(*columns, strict=True)}
