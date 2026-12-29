"""The catalog tables (migration 20261211_1300_catalog) and their bulk reads and writes, in the shape of the
canonical contracts. Every function runs inside a tenant transaction (horizon.core.unit_of_work)."""

from __future__ import annotations

import hashlib
import io
import json
from collections.abc import Iterator
from datetime import date, datetime
from typing import Any
from uuid import UUID

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Float,
    Integer,
    MetaData,
    Select,
    SmallInteger,
    Table,
    Text,
    Uuid,
    case,
    func,
    or_,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.canonical.validation import arrow_schema
from horizon.core.ids import uuid7
from horizon.modules.catalog.domain.attributes import parse_attributes
from horizon.modules.catalog.domain.errors import InvalidHierarchy

BATCH_ROWS = 10_000  # rows per statement: bounded memory and statement time for any upload
_SQL_TYPES = {"string": "text", "date": "date", "int64": "bigint", "float64": "double precision"}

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
        Column("placeholder", Boolean, nullable=False),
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
            "locations",
            "location_code",
            Column("name", Text),
            Column("location_type", Text),
            Column("region", Text),
            Column("state", Text),
            Column("municipality_code", Text),
        ),
        "location_code",
    ),
    "customers": (
        _entity("customers", "customer_code", Column("name", Text), Column("segment", Text), Column("region", Text)),
        "customer_code",
    ),
    "channels": (_entity("channels", "channel_code", Column("name", Text)), "channel_code"),
}


def _history(entity: Table) -> Table:
    """The versions of an entity: its columns as they were, from `valid_from` on."""
    own = [Column(c.name, c.type) for c in entity.c if c.name not in ("tenant_id", "id", "updated_at")]
    return Table(
        f"{entity.name}_history",
        metadata,
        Column("tenant_id", Uuid, primary_key=True),
        Column("entity_id", Uuid, primary_key=True),
        *own,
        Column("valid_from", DateTime(timezone=True), primary_key=True),
        Column("batch_id", Uuid),
    )


HISTORY_TABLES: dict[str, Table] = {name: _history(table) for name, (table, _) in ENTITY_TABLES.items()}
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
    Column("content_sha256", Text),
    Column("created_at", DateTime(timezone=True)),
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


def _batches(table: pa.Table) -> Iterator[pa.Table]:
    for start in range(0, table.num_rows, BATCH_ROWS):
        yield table.slice(start, BATCH_ROWS)


def _values(batch: pa.Table, name: str) -> list[Any]:
    """A column as a list; an optional column the upload left out is all null, as the contract says."""
    if name in batch.column_names:
        return batch.column(name).to_pylist()
    return [None] * batch.num_rows


def _with_history(dataset: str, change: str) -> str:
    """`change`, a statement on the dataset's table aliased `t`, and a history row for every row it writes, in
    one statement: an entity cannot change without its history. The time is taken as each history row is written,
    after the entity's row lock, so an entity's versions are in the order they committed."""
    table, _ = ENTITY_TABLES[dataset]
    names = ", ".join(c.name for c in CONTRACTS[dataset].columns)
    returned = ", ".join(f"t.{c.name}" for c in CONTRACTS[dataset].columns)
    # Identifiers come from the contracts and the table definitions, never from the upload; values are bound.
    return f"""
        WITH changed AS (
            {change}
            RETURNING t.tenant_id, t.id, t.active, t.placeholder, {returned}
        )
        INSERT INTO catalog.{table.name}_history
            (tenant_id, entity_id, active, placeholder, {names}, valid_from, batch_id)
        SELECT tenant_id, id, active, placeholder, {names}, clock_timestamp(), CAST(:batch_id AS uuid) FROM changed
    """  # noqa: S608


def lock_key(tenant_id: UUID, dataset: str) -> str:
    return f"catalog.master_data:{tenant_id}:{dataset}"


async def lock_entities(connection: AsyncConnection, tenant_id: UUID, dataset: str) -> None:
    """Let one full load of the dataset at a time run, until this transaction ends."""
    key = {"key": lock_key(tenant_id, dataset)}
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), key)


async def lock_hierarchies(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Let one load of the tenant's levels, nodes and leaves at a time run, until this transaction ends."""
    key = f"catalog.hierarchies:{tenant_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def upsert_entities(
    connection: AsyncConnection,
    tenant_id: UUID,
    dataset: str,
    rows: pa.Table,
    *,
    batch_id: UUID | None = None,
    only_new: bool = False,
) -> int:
    """Insert new codes and update known ones whose values changed; ids of known codes never change.

    Each batch is one statement over `unnest` of column arrays: no per-row round trips, and a row that is
    already identical is not rewritten (no dead tuple, no history row, `updated_at` keeps meaning "last change").
    A placeholder is never identical: the load replaces it, with the same values too, and clears its mark.
    With `only_new`, a code the dataset already has is left as it is. Returns the rows inserted or changed.
    """
    table, code = ENTITY_TABLES[dataset]
    columns = [c for c in CONTRACTS[dataset].columns if c.name != "attributes"]
    names = [c.name for c in columns]
    changed = [*(n for n in names if n != code), "attributes"]
    arrays = ", ".join(f"CAST(:{c.name} AS {_SQL_TYPES[c.type]}[])" for c in columns)
    update = f"""DO UPDATE
            SET {", ".join(f"{n} = excluded.{n}" for n in changed)}, active = true, placeholder = false,
                updated_at = now()
            WHERE ({", ".join(f"t.{n}" for n in changed)}, t.active, t.placeholder)
                IS DISTINCT FROM ({", ".join(f"excluded.{n}" for n in changed)}, true, false)"""  # noqa: S608 - names from the contract
    statement = text(
        _with_history(
            dataset,
            f"""
            INSERT INTO catalog.{table.name} AS t (tenant_id, id, {", ".join(names)}, attributes)
            SELECT CAST(:tenant_id AS uuid), u.id, {", ".join(f"u.{n}" for n in names)}, CAST(u.attributes AS jsonb)
            FROM unnest(CAST(:id AS uuid[]), {arrays}, CAST(:attributes AS text[]))
                AS u(id, {", ".join(names)}, attributes)
            ON CONFLICT (tenant_id, {code}) {"DO NOTHING" if only_new else update}
            """,  # noqa: S608
        )
    )
    written = 0
    # Every load writes codes in the same order, so two concurrent loads never wait on each other in a cycle.
    for batch in _batches(rows.sort_by(code)):
        attributes = _values(batch, "attributes")
        parameters: dict[str, Any] = {
            "tenant_id": tenant_id,
            "batch_id": batch_id,
            "id": [uuid7() for _ in range(batch.num_rows)],
            **{name: _values(batch, name) for name in names},
            "attributes": [json.dumps(parse_attributes(value)) for value in attributes],
        }
        result = await connection.execute(statement, parameters)
        written += result.rowcount
    return written


# What a placeholder holds in each NOT NULL column besides its code: the code as its name, and the neutral value of
# each required code (a unit, an active item, a virtual location). Values are SQL literals or the code itself.
_PLACEHOLDER_VALUES: dict[str, dict[str, str]] = {
    "items": {"description": "u.code", "uom": "'UN'", "lifecycle_status": "'active'"},
    "locations": {"name": "u.code", "location_type": "'virtual'"},
    "customers": {"name": "u.code"},
    "channels": {"name": "u.code"},
}


async def missing_codes(connection: AsyncConnection, dataset: str, codes: list[str]) -> list[str]:
    """The codes the dataset has no row for, placeholder, active or not, in code order. None when the dataset has
    no rows at all: no master data, nothing a code could be missing from. Takes no lock."""
    table, code = ENTITY_TABLES[dataset]
    if (await connection.execute(text(f"SELECT NOT EXISTS (SELECT FROM catalog.{table.name})"))).scalar_one():  # noqa: S608
        return []
    statement = text(
        f"""
        SELECT u.code FROM unnest(CAST(:codes AS text[])) AS u(code)
        WHERE NOT EXISTS (SELECT FROM catalog.{table.name} AS e WHERE e.{code} = u.code)
        """  # noqa: S608
    )
    ordered = sorted(set(codes))
    missing: list[str] = []
    for start in range(0, len(ordered), BATCH_ROWS):
        result = await connection.execute(statement, {"codes": ordered[start : start + BATCH_ROWS]})
        missing.extend(result.scalars())
    return sorted(missing)


async def add_placeholders(
    connection: AsyncConnection, tenant_id: UUID, dataset: str, codes: list[str], *, batch_id: UUID
) -> int:
    """Add a placeholder entity for each of the codes the dataset still has no row for, with a history row each.
    Call it under `lock_entities`, with codes from `missing_codes`. Returns how many it added."""
    table, code = ENTITY_TABLES[dataset]
    values = _PLACEHOLDER_VALUES[dataset]
    statement = text(
        _with_history(
            dataset,
            f"""
            INSERT INTO catalog.{table.name} AS t (tenant_id, id, {code}, {", ".join(values)}, placeholder)
            SELECT CAST(:tenant_id AS uuid), u.id, u.code, {", ".join(values.values())}, true
            FROM unnest(CAST(:id AS uuid[]), CAST(:code AS text[])) AS u(id, code)
            WHERE NOT EXISTS (SELECT FROM catalog.{table.name} AS e WHERE e.{code} = u.code)
            ON CONFLICT (tenant_id, {code}) DO NOTHING
            """,  # noqa: S608
        )
    )
    added = 0
    ordered = sorted(set(codes))  # the order every writer of the dataset uses
    for start in range(0, len(ordered), BATCH_ROWS):
        part = ordered[start : start + BATCH_ROWS]
        parameters = {"tenant_id": tenant_id, "batch_id": batch_id, "id": [uuid7() for _ in part], "code": part}
        added += (await connection.execute(statement, parameters)).rowcount
    return added


async def deactivate_missing(connection: AsyncConnection, dataset: str, rows: pa.Table, *, batch_id: UUID) -> int:
    """Mark the active entities whose code is not in `rows` inactive: nothing is deleted. Returns how many.

    Call it under `lock_entities`. A short file for a large catalog misses most of it, so the writes go in
    statements of BATCH_ROWS, each well inside the statement timeout."""
    table, code = ENTITY_TABLES[dataset]
    missing = text(
        f"""
        SELECT t.id FROM catalog.{table.name} AS t
        WHERE t.active AND NOT EXISTS (SELECT FROM unnest(CAST(:codes AS text[])) AS u(code) WHERE u.code = t.{code})
        ORDER BY t.{code}
        """  # noqa: S608
    )
    ids = list((await connection.execute(missing, {"codes": rows.column(code).to_pylist()})).scalars())
    return await deactivate_entities(connection, dataset, ids, batch_id=batch_id)


async def deactivate_entities(
    connection: AsyncConnection, dataset: str, ids: list[UUID], *, batch_id: UUID | None = None
) -> int:
    """Mark the entities inactive, with a history row each; one that already is stays as it is. Returns how many."""
    table, _ = ENTITY_TABLES[dataset]
    statement = text(
        _with_history(
            dataset,
            f"""
            UPDATE catalog.{table.name} AS t SET active = false, updated_at = now()
            WHERE t.id = ANY(CAST(:ids AS uuid[])) AND t.active
            """,  # noqa: S608
        )
    )
    changed = 0
    for start in range(0, len(ids), BATCH_ROWS):
        parameters = {"ids": ids[start : start + BATCH_ROWS], "batch_id": batch_id}
        changed += (await connection.execute(statement, parameters)).rowcount
    return changed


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


async def unknown_location_codes(connection: AsyncConnection, codes: list[str]) -> list[str]:
    """The codes, in code order, that no location of the tenant has, placeholders counted as known."""
    statement = text(
        """
        SELECT u.code FROM unnest(CAST(:codes AS text[])) AS u(code)
        WHERE NOT EXISTS (SELECT FROM catalog.locations AS e WHERE e.location_code = u.code)
        ORDER BY u.code
        """
    )
    return [row[0] for row in await connection.execute(statement, {"codes": sorted(set(codes))})]


async def read_places(connection: AsyncConnection) -> dict[str, tuple[str | None, str | None]]:
    """The state and municipality code of every location that has either, by location code."""
    locations, _ = ENTITY_TABLES["locations"]
    query = select(locations.c.location_code, locations.c.state, locations.c.municipality_code).where(
        locations.c.state.is_not(None) | locations.c.municipality_code.is_not(None)
    )
    result = await connection.stream(query)
    return {row[0]: (row[1], row[2]) async for row in result}


async def read_codes(connection: AsyncConnection, dataset: str, *, active_only: bool) -> pa.StringArray:
    """Every loaded code of a dataset, without the rest of its rows. Placeholders are left out: nobody loaded them,
    so a fact that names one still names a code that master data does not describe."""
    table, code = ENTITY_TABLES[dataset]
    query = select(table.c[code]).where(table.c.placeholder.is_(False))
    if active_only:
        query = query.where(table.c.active)
    result = await connection.stream(query)
    chunks = [pa.array([row[0] for row in part], pa.string()) async for part in result.partitions(BATCH_ROWS)]
    return pa.concat_arrays(chunks) if chunks else pa.array([], pa.string())


async def read_ended_items(connection: AsyncConnection, as_of: date) -> pa.Table:
    """The items no longer sold at `as_of`, by code, with the last day sold where it is known. Placeholders are left
    out: nobody loaded them, so they say nothing about sales."""
    items, _ = ENTITY_TABLES["items"]
    ended = items.c.end_date < as_of
    stopped = ~items.c.active | ((items.c.lifecycle_status == "discontinued") & items.c.end_date.is_(None))
    query = (
        select(items.c.item_code, case((ended, items.c.end_date)))
        .where(items.c.placeholder.is_(False), or_(ended, stopped))
        .order_by(items.c.item_code)
    )
    return await _item_dates(connection, query, "last_day_sold")


async def read_launched_items(connection: AsyncConnection, day: date) -> pa.Table:
    """The items launched after `day`, by code, with their launch date. Placeholders have none."""
    items, _ = ENTITY_TABLES["items"]
    query = select(items.c.item_code, items.c.launch_date).where(items.c.launch_date > day).order_by(items.c.item_code)
    return await _item_dates(connection, query, "launch_date")


async def read_unit_costs(connection: AsyncConnection, tenant_id: UUID, before: datetime) -> pa.Table:
    """The cost of one unit of each item that had one just before `before`, by code: `item_code` and `unit_cost`. It
    waits for a load that is running, whose versions may be from before then: so every read as of a time is the same."""
    lock = text("SELECT pg_advisory_xact_lock_shared(hashtextextended(:key, 0))")
    await connection.execute(lock, {"key": lock_key(tenant_id, "items")})
    versions = HISTORY_TABLES["items"].c
    latest = (
        select(versions.item_code, versions.unit_cost)
        .distinct(versions.entity_id)
        .where(versions.valid_from < before)
        .order_by(versions.entity_id, versions.valid_from.desc())
        .subquery("latest")
    )
    query = select(latest.c.item_code, latest.c.unit_cost).where(latest.c.unit_cost.is_not(None))
    fields: list[pa.Field[pa.DataType]] = [pa.field("item_code", pa.string()), pa.field("unit_cost", pa.float64())]
    schema = pa.schema(fields)
    result = await connection.stream(query.order_by(latest.c.item_code))
    batches = []
    async for part in result.partitions(BATCH_ROWS):
        codes, costs = zip(*part, strict=True)
        arrays: list[pa.Array[Any]] = [
            pa.array(codes, pa.string()),
            pa.array([float(cost) for cost in costs], pa.float64()),
        ]
        batches.append(pa.RecordBatch.from_arrays(arrays, schema=schema))
    return pa.Table.from_batches(batches, schema=schema)


async def _item_dates(connection: AsyncConnection, query: Select[Any], name: str) -> pa.Table:
    """The rows of `query`, an item code and a date, with the date in the column `name`."""
    fields: list[pa.Field[pa.DataType]] = [pa.field("item_code", pa.string()), pa.field(name, pa.date32())]
    schema = pa.schema(fields)
    result = await connection.stream(query)
    batches = [
        pa.RecordBatch.from_pylist([{"item_code": row[0], name: row[1]} for row in part], schema=schema)
        async for part in result.partitions(BATCH_ROWS)
    ]
    return pa.Table.from_batches(batches, schema=schema)


def content_digest(*tables: pa.Table) -> str:
    """A SHA-256 of the tables' rows in a fixed order: equal content, equal digest, however the rows came."""
    digest = hashlib.sha256()
    for table in tables:
        ordered = table.sort_by([(name, "ascending") for name in table.column_names])
        sink = io.BytesIO()
        pacsv.write_csv(ordered, sink)  # text, so bytes under null slots never reach the digest
        digest.update(sink.getvalue())
    return digest.hexdigest()


# Node and leaf rows carry their node ids, mapped in Python from the ids this load generates: no join on
# tables the same transaction just filled, whose planner statistics are still empty (a join there degrades
# to nested loops over every pair of rows).
_INSERT_NODES = text(
    """
    INSERT INTO catalog.hierarchy_nodes (tenant_id, id, version_id, level, node_code, name, parent_id)
    SELECT CAST(:tenant_id AS uuid), u.id, CAST(:version_id AS uuid), :level, u.node_code, u.name, u.parent_id
    FROM unnest(CAST(:id AS uuid[]), CAST(:node_code AS text[]), CAST(:name AS text[]), CAST(:parent_id AS uuid[]))
        AS u(id, node_code, name, parent_id)
    """
)
_INSERT_LEAVES = text(
    """
    INSERT INTO catalog.hierarchy_leaves (tenant_id, version_id, member_code, node_id)
    SELECT CAST(:tenant_id AS uuid), CAST(:version_id AS uuid), u.member_code, u.node_id
    FROM unnest(CAST(:member_code AS text[]), CAST(:node_id AS uuid[])) AS u(member_code, node_id)
    """
)


async def lock_hierarchy(connection: AsyncConnection, tenant_id: UUID, dimension: str) -> None:
    """Let one new version of one hierarchy at a time be made, until this transaction ends, so version numbers never
    collide. Taking it again in the same transaction changes nothing."""
    key = f"catalog.hierarchy:{tenant_id}:{dimension}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def insert_hierarchy_version(
    connection: AsyncConnection, tenant_id: UUID, dimension: str, levels: pa.Table, nodes: pa.Table, leaves: pa.Table
) -> tuple[int, bool]:
    """A new version of one hierarchy, unless its content equals the latest. Returns the version number, and
    whether this call added it."""
    await lock_hierarchy(connection, tenant_id, dimension)
    digest = content_digest(levels, nodes, leaves)
    await connection.execute(
        insert(hierarchies).values(tenant_id=tenant_id, id=uuid7(), dimension=dimension).on_conflict_do_nothing()
    )
    hierarchy_id = (
        await connection.execute(select(hierarchies.c.id).where(hierarchies.c.dimension == dimension))
    ).scalar_one()
    latest = (
        await connection.execute(
            select(hierarchy_versions.c.version, hierarchy_versions.c.content_sha256)
            .where(hierarchy_versions.c.hierarchy_id == hierarchy_id)
            .order_by(hierarchy_versions.c.version.desc())
            .limit(1)
        )
    ).one_or_none()
    if latest is not None and latest.content_sha256 == digest:
        return int(latest.version), False  # a reload of the same tree adds nothing: versions grow only with change
    version, version_id = (latest.version if latest is not None else 0) + 1, uuid7()
    await connection.execute(
        insert(hierarchy_versions).values(
            tenant_id=tenant_id, id=version_id, hierarchy_id=hierarchy_id, version=version, content_sha256=digest
        )
    )
    await connection.execute(
        insert(hierarchy_levels),
        [
            {"tenant_id": tenant_id, "version_id": version_id, "level": r["level"], "name": r["level_name"]}
            for r in levels.to_pylist()
        ],
    )
    scope = {"tenant_id": tenant_id, "version_id": version_id}
    node_ids = {code: uuid7() for code in nodes.column("node_code").to_pylist()}
    for level in sorted(
        {int(level) for level in nodes.column("level").to_pylist() if level is not None}, reverse=True
    ):  # top level first
        at_level = nodes.filter(pc.equal(nodes.column("level"), pa.scalar(level, pa.int64())))
        for batch in _batches(at_level.sort_by("node_code")):
            codes = batch.column("node_code").to_pylist()
            await connection.execute(
                _INSERT_NODES,
                {
                    **scope,
                    "level": level,
                    "id": [node_ids[code] for code in codes],
                    "node_code": codes,
                    "name": batch.column("node_name").to_pylist(),
                    "parent_id": [
                        node_ids.get(p) if p is not None else None for p in batch.column("parent_code").to_pylist()
                    ],
                },
            )
    for batch in _batches(leaves.sort_by("member_code")):
        parents = [node_ids.get(code) for code in batch.column("node_code").to_pylist()]
        # Nodes and leaves point at nodes by the ids generated above, so they only reach this version, and
        # check_hierarchy has already checked parents, levels and leaves. That is why these tables keep no
        # per-row keys inside the version: on rows the same transaction filled, the planner has no statistics,
        # and each key lookup scans the table (about 15 s per 200,000 leaves, quadratic for nodes).
        if None in parents:
            raise InvalidHierarchy(f"{dimension}: {parents.count(None)} leaves name no node")
        await connection.execute(
            _INSERT_LEAVES, {**scope, "member_code": batch.column("member_code").to_pylist(), "node_id": parents}
        )
    await _check_members(connection, dimension, version_id)
    return version, True


async def any_master_data(conn: AsyncConnection) -> bool:
    tables = (*(table for table, _ in ENTITY_TABLES.values()), hierarchies)
    return bool((await conn.execute(select(or_(*(select(table).exists() for table in tables))))).scalar_one())


MEMBER_TABLES = {"product": "items", "location": "locations", "customer": "customers", "channel": "channels"}


async def _check_members(connection: AsyncConnection, dimension: str, version_id: UUID) -> None:
    """Every leaf names an entity of the tenant: one anti-join probing the entity's (tenant_id, code) index."""
    table, code = ENTITY_TABLES[MEMBER_TABLES[dimension]]
    leaf = hierarchy_leaves
    known = (
        select(table.c.id).where(table.c.tenant_id == leaf.c.tenant_id, table.c[code] == leaf.c.member_code).exists()
    )
    orphans = await connection.scalar(select(func.count()).where(leaf.c.version_id == version_id, ~known))
    if orphans:
        raise InvalidHierarchy(f"{dimension}: {orphans} leaves name no known {MEMBER_TABLES[dimension]} code")


async def read_hierarchy(
    connection: AsyncConnection, dimension: str
) -> tuple[int, pa.Table, pa.Table, pa.Table] | None:
    """The latest version of one hierarchy: its number, and its levels, nodes and leaves in contract shape.

    Node codes are mapped in Python from the version's nodes, which are few, so reading never joins the large
    leaves table (see the note above _INSERT_NODES); leaves stream in batches through a server-side cursor.
    """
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
    nodes = (
        await connection.execute(
            select(
                hierarchy_nodes.c.id,
                hierarchy_nodes.c.level,
                hierarchy_nodes.c.node_code,
                hierarchy_nodes.c.name,
                hierarchy_nodes.c.parent_id,
            )
            .where(hierarchy_nodes.c.version_id == version_id)
            .order_by(hierarchy_nodes.c.node_code)
        )
    ).all()
    code_of = {row.id: row.node_code for row in nodes}
    leaves_schema = arrow_schema(CONTRACTS["hierarchy_leaves"])
    leaf_batches = []
    result = await connection.stream(
        select(hierarchy_leaves.c.member_code, hierarchy_leaves.c.node_id)
        .where(hierarchy_leaves.c.version_id == version_id)
        .order_by(hierarchy_leaves.c.member_code)
    )
    async for part in result.partitions(BATCH_ROWS):
        members = [row.member_code for row in part]
        leaf_batches.append(
            pa.RecordBatch.from_arrays(
                [
                    pa.array([dimension] * len(members), pa.string()),
                    pa.array(members, pa.string()),
                    pa.array([code_of[row.node_id] for row in part], pa.string()),
                ],
                schema=leaves_schema,
            )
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
                    "parent_code": code_of[r.parent_id] if r.parent_id is not None else None,
                }
                for r in nodes
            ],
            schema=arrow_schema(CONTRACTS["hierarchy_nodes"]),
        ),
        pa.Table.from_batches(leaf_batches, schema=leaves_schema),
    )
