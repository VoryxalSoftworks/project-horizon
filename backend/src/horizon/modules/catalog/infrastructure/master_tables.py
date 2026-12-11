"""The catalog tables (migration 20261211_1300_catalog) and their bulk reads and writes, in the shape of the
canonical contracts. Every function runs inside a tenant transaction (horizon.core.unit_of_work)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pyarrow as pa
from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    MetaData,
    SmallInteger,
    Table,
    Text,
    Uuid,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.canonical.validation import arrow_schema
from horizon.core.ids import uuid7
from horizon.modules.catalog.domain.errors import InvalidAttributes, InvalidHierarchy

BATCH_ROWS = 5_000  # rows per round of inserts: bounded memory and statement size for any upload

metadata = MetaData(schema="catalog")


def _entity(name: str, code: str, *columns: Column[Any]) -> Table:
    return Table(
        name,
        metadata,
        Column("tenant_id", Uuid, primary_key=True),
        Column("id", Uuid, primary_key=True),
        Column(code, Text, nullable=False),
        *columns,
        Column("attributes", JSONB, nullable=False),
        Column("active", Boolean, nullable=False),
        Column("updated_at", DateTime(timezone=True), nullable=False),
    )


ENTITY_TABLES: dict[str, tuple[Table, str]] = {
    "items": (
        _entity(
            "items",
            "item_code",
            Column("description", Text),
            Column("uom", Text),
            Column("unit_cost", Float),
            Column("unit_price", Float),
            Column("lifecycle_status", Text),
            Column("launch_date", Date),
            Column("end_date", Date),
        ),
        "item_code",
    ),
    "locations": (
        _entity(
            "locations", "location_code", Column("name", Text), Column("location_type", Text), Column("region", Text)
        ),
        "location_code",
    ),
    "customers": (
        _entity("customers", "customer_code", Column("name", Text), Column("segment", Text), Column("region", Text)),
        "customer_code",
    ),
    "channels": (_entity("channels", "channel_code", Column("name", Text)), "channel_code"),
}
hierarchies = Table(
    "hierarchies",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("dimension", Text),
)
hierarchy_versions = Table(
    "hierarchy_versions",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("hierarchy_id", Uuid),
    Column("version", Integer),
)
hierarchy_levels = Table(
    "hierarchy_levels",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("version_id", Uuid, primary_key=True),
    Column("level", SmallInteger, primary_key=True),
    Column("name", Text),
)
hierarchy_nodes = Table(
    "hierarchy_nodes",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("version_id", Uuid),
    Column("level", SmallInteger),
    Column("node_code", Text),
    Column("name", Text),
    Column("parent_id", Uuid),
)
hierarchy_leaves = Table(
    "hierarchy_leaves",
    metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("version_id", Uuid, primary_key=True),
    Column("member_code", Text, primary_key=True),
    Column("node_id", Uuid),
)


def _batches(table: pa.Table) -> Iterator[list[dict[str, Any]]]:
    for batch in table.to_batches(max_chunksize=BATCH_ROWS):
        if batch.num_rows:  # an empty executemany would run one INSERT without values
            yield batch.to_pylist()


def _attributes(value: object) -> dict[str, Any]:
    if value is None:
        return {}
    try:
        parsed = json.loads(str(value), parse_constant=_no_constant)
    except (json.JSONDecodeError, ValueError):
        parsed = None
    if not isinstance(parsed, dict):
        raise InvalidAttributes("attributes must be a JSON object, without NaN or Infinity")
    if "\\u0000" in json.dumps(parsed):
        raise InvalidAttributes("attributes must not contain the NUL character")  # jsonb refuses it
    return parsed


def _no_constant(name: str) -> None:
    raise ValueError(name)


async def upsert_entities(connection: AsyncConnection, tenant_id: UUID, dataset: str, rows: pa.Table) -> int:
    """Insert new codes and update known ones; ids of known codes never change. Returns the rows written."""
    table, code = ENTITY_TABLES[dataset]
    columns = [c.name for c in CONTRACTS[dataset].columns if c.name != "attributes"]
    written = 0
    # Every load writes codes in the same order, so two concurrent loads never wait on each other in a cycle.
    for batch in _batches(rows.sort_by(code)):
        values = [
            {
                "tenant_id": tenant_id,
                "id": uuid7(),
                **{name: row.get(name) for name in columns},
                "attributes": _attributes(row.get("attributes")),
                "active": True,
            }
            for row in batch
        ]
        statement = insert(table)
        statement = statement.on_conflict_do_update(
            index_elements=[table.c.tenant_id, table.c[code]],
            set_={
                **{name: statement.excluded[name] for name in (*columns, "attributes", "active") if name != code},
                "updated_at": func.now(),
            },
        )
        await connection.execute(statement, values)
        written += len(values)
    return written


async def read_entities(connection: AsyncConnection, dataset: str) -> pa.Table:
    """The tenant's active rows of a dataset, in its contract's shape, ordered by code."""
    table, code = ENTITY_TABLES[dataset]
    contract = CONTRACTS[dataset]
    names = [c.name for c in contract.columns]
    schema = arrow_schema(contract)
    result = await connection.stream(
        select(*(table.c[name] for name in names)).where(table.c.active).order_by(table.c[code])
    )
    batches = []
    async for part in result.partitions(BATCH_ROWS):  # a server-side cursor: Python holds one batch at a time
        columns = [list(values) for values in zip(*part, strict=True)]
        at = names.index("attributes")
        columns[at] = [json.dumps(value, sort_keys=True) if value else None for value in columns[at]]
        batches.append(
            pa.RecordBatch.from_arrays(
                [pa.array(c, f.type) for c, f in zip(columns, schema, strict=True)], schema=schema
            )
        )
    return pa.Table.from_batches(batches, schema=schema)


async def insert_hierarchy_version(
    connection: AsyncConnection, tenant_id: UUID, dimension: str, levels: pa.Table, nodes: pa.Table, leaves: pa.Table
) -> int:
    """A new version of one hierarchy, with its levels, nodes and leaves. Returns the version number."""
    # One load at a time per tenant and hierarchy, so version numbers never collide.
    await connection.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"catalog.hierarchy:{tenant_id}:{dimension}"},
    )
    await connection.execute(
        insert(hierarchies).values(tenant_id=tenant_id, id=uuid7(), dimension=dimension).on_conflict_do_nothing()
    )
    hierarchy_id = (
        await connection.execute(select(hierarchies.c.id).where(hierarchies.c.dimension == dimension))
    ).scalar_one()
    latest = await connection.scalar(
        select(func.max(hierarchy_versions.c.version)).where(hierarchy_versions.c.hierarchy_id == hierarchy_id)
    )
    version, version_id = (latest or 0) + 1, uuid7()
    await connection.execute(
        insert(hierarchy_versions).values(
            tenant_id=tenant_id, id=version_id, hierarchy_id=hierarchy_id, version=version
        )
    )
    await connection.execute(
        insert(hierarchy_levels),
        [
            {"tenant_id": tenant_id, "version_id": version_id, "level": r["level"], "name": r["level_name"]}
            for r in levels.to_pylist()
        ],
    )
    node_rows = sorted(nodes.to_pylist(), key=lambda row: -row["level"])  # parents first: the foreign key sees them
    ids = {row["node_code"]: uuid7() for row in node_rows}
    for start in range(0, len(node_rows), BATCH_ROWS):
        await connection.execute(
            insert(hierarchy_nodes),
            [
                {
                    "tenant_id": tenant_id,
                    "id": ids[row["node_code"]],
                    "version_id": version_id,
                    "level": row["level"],
                    "node_code": row["node_code"],
                    "name": row["node_name"],
                    "parent_id": ids[row["parent_code"]] if row["parent_code"] is not None else None,
                }
                for row in node_rows[start : start + BATCH_ROWS]
            ],
        )
    for batch in _batches(leaves.sort_by("member_code")):
        await connection.execute(
            insert(hierarchy_leaves),
            [
                {
                    "tenant_id": tenant_id,
                    "version_id": version_id,
                    "member_code": r["member_code"],
                    "node_id": ids[r["node_code"]],
                }
                for r in batch
            ],
        )
    await _check_members(connection, dimension, version_id)
    return version


MEMBER_TABLES = {"product": "items", "location": "locations", "customer": "customers", "channel": "channels"}


async def _check_members(connection: AsyncConnection, dimension: str, version_id: UUID) -> None:
    """Every leaf names an entity of the tenant; checked in the database, so it scales with the load."""
    table, code = ENTITY_TABLES[MEMBER_TABLES[dimension]]
    orphans = await connection.scalar(
        select(func.count())
        .select_from(hierarchy_leaves)
        .outerjoin(
            table,
            (table.c.tenant_id == hierarchy_leaves.c.tenant_id) & (table.c[code] == hierarchy_leaves.c.member_code),
        )
        .where(hierarchy_leaves.c.version_id == version_id, table.c.id.is_(None))
    )
    if orphans:
        raise InvalidHierarchy(f"{dimension}: {orphans} leaves name no known {MEMBER_TABLES[dimension]} code")


async def read_hierarchy(
    connection: AsyncConnection, dimension: str
) -> tuple[int, pa.Table, pa.Table, pa.Table] | None:
    """The latest version of one hierarchy: its number, and its levels, nodes and leaves in contract shape."""
    found = (
        await connection.execute(
            select(hierarchy_versions.c.id, hierarchy_versions.c.version)
            .join(
                hierarchies,
                (hierarchies.c.tenant_id == hierarchy_versions.c.tenant_id)
                & (hierarchies.c.id == hierarchy_versions.c.hierarchy_id),
            )
            .where(hierarchies.c.dimension == dimension)
            .order_by(hierarchy_versions.c.version.desc())
            .limit(1)
        )
    ).one_or_none()
    if found is None:
        return None
    version_id, version = found
    levels = await connection.execute(
        select(hierarchy_levels.c.level, hierarchy_levels.c.name)
        .where(hierarchy_levels.c.version_id == version_id)
        .order_by(hierarchy_levels.c.level)
    )
    parent = hierarchy_nodes.alias("parent")
    nodes = await connection.execute(
        select(
            hierarchy_nodes.c.level,
            hierarchy_nodes.c.node_code,
            hierarchy_nodes.c.name,
            parent.c.node_code.label("parent_code"),
        )
        .outerjoin(
            parent, (parent.c.tenant_id == hierarchy_nodes.c.tenant_id) & (parent.c.id == hierarchy_nodes.c.parent_id)
        )
        .where(hierarchy_nodes.c.version_id == version_id)
        .order_by(hierarchy_nodes.c.node_code)
    )
    leaves = await connection.execute(
        select(hierarchy_leaves.c.member_code, hierarchy_nodes.c.node_code)
        .join(
            hierarchy_nodes,
            (hierarchy_nodes.c.tenant_id == hierarchy_leaves.c.tenant_id)
            & (hierarchy_nodes.c.id == hierarchy_leaves.c.node_id),
        )
        .where(hierarchy_leaves.c.version_id == version_id)
        .order_by(hierarchy_leaves.c.member_code)
    )
    return (
        version,
        pa.Table.from_pylist(
            [{"hierarchy": dimension, "level": r.level, "level_name": r.name} for r in levels],
            schema=arrow_schema(CONTRACTS["hierarchy_levels"]),
        ),
        pa.Table.from_pylist(
            [
                {
                    "hierarchy": dimension,
                    "level": r.level,
                    "node_code": r.node_code,
                    "node_name": r.name,
                    "parent_code": r.parent_code,
                }
                for r in nodes
            ],
            schema=arrow_schema(CONTRACTS["hierarchy_nodes"]),
        ),
        pa.Table.from_pylist(
            [{"hierarchy": dimension, "member_code": r.member_code, "node_code": r.node_code} for r in leaves],
            schema=arrow_schema(CONTRACTS["hierarchy_leaves"]),
        ),
    )
