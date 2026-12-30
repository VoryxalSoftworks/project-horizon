"""Pages of the hierarchies' versions, nodes and leaves. Every function runs inside a tenant transaction."""

from __future__ import annotations

from collections.abc import Collection
from typing import Any
from uuid import UUID

from sqlalchemy import Select, func, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.catalog.domain.hierarchy_versions import HierarchyVersion, Leaf, Level, Node
from horizon.modules.catalog.infrastructure.master_tables import (
    ENTITY_TABLES,
    hierarchies,
    hierarchy_leaves,
    hierarchy_levels,
    hierarchy_nodes,
    hierarchy_versions,
)

# What the leaves of each hierarchy are.
_MEMBERS = {"product": "items", "location": "locations", "customer": "customers", "channel": "channels"}


def _versions() -> Select[Any]:
    of_hierarchy = (hierarchies.c.tenant_id == hierarchy_versions.c.tenant_id) & (
        hierarchies.c.id == hierarchy_versions.c.hierarchy_id
    )
    return select(
        hierarchies.c.dimension,
        hierarchy_versions.c.version,
        hierarchy_versions.c.created_at,
        hierarchy_versions.c.id,
    ).select_from(hierarchy_versions.join(hierarchies, of_hierarchy))


def _latest() -> Select[Any]:
    """The latest version of each hierarchy."""
    newer = hierarchy_versions.alias("newer")
    return _versions().where(
        ~(
            select(newer.c.id)
            .where(
                newer.c.tenant_id == hierarchy_versions.c.tenant_id,
                newer.c.hierarchy_id == hierarchy_versions.c.hierarchy_id,
                newer.c.version > hierarchy_versions.c.version,
            )
            .exists()
        )
    )


async def read_latest(connection: AsyncConnection) -> dict[str, tuple[UUID, int]]:
    """The id and number of each hierarchy's latest version, by the hierarchy's name."""
    rows = await connection.execute(_latest().order_by(hierarchies.c.dimension))
    return {row.dimension: (row.id, row.version) for row in rows}


async def read_latest_page(connection: AsyncConnection, page: PageParams) -> tuple[list[HierarchyVersion], str | None]:
    """The latest version of each hierarchy the tenant has, by name."""
    key = [hierarchies.c.dimension]
    rows, cursor = await paginate(connection, _latest(), key, page, query_id=query_digest("catalog.hierarchies"))
    return [HierarchyVersion(row.dimension, row.version, row.created_at) for row in rows], cursor


async def read_version_page(
    connection: AsyncConnection, hierarchy: str, page: PageParams
) -> tuple[list[HierarchyVersion], str | None]:
    """The hierarchy's versions, the newest first."""
    rows, cursor = await paginate(
        connection,
        _versions().where(hierarchies.c.dimension == hierarchy),
        [hierarchy_versions.c.version],
        page,
        query_id=query_digest("catalog.hierarchy_versions", hierarchy),
        descending=True,
    )
    return [HierarchyVersion(row.dimension, row.version, row.created_at) for row in rows], cursor


async def latest_version(connection: AsyncConnection, hierarchy: str) -> int:
    """The number of the hierarchy's latest version; 0 when it has none."""
    query = _versions().where(hierarchies.c.dimension == hierarchy).order_by(hierarchy_versions.c.version.desc())
    row = (await connection.execute(query.limit(1))).one_or_none()
    return 0 if row is None else int(row.version)


async def find_version(
    connection: AsyncConnection, hierarchy: str, version: int
) -> tuple[UUID, HierarchyVersion] | None:
    query = _versions().where(hierarchies.c.dimension == hierarchy, hierarchy_versions.c.version == version)
    row = (await connection.execute(query)).one_or_none()
    return None if row is None else (row.id, HierarchyVersion(row.dimension, row.version, row.created_at))


async def read_levels(connection: AsyncConnection, version_id: UUID) -> list[Level]:
    """The version's levels, the leaves' first."""
    levels = hierarchy_levels
    query = select(levels.c.level, levels.c.name).where(levels.c.version_id == version_id).order_by(levels.c.level)
    return [Level(row.level, row.name) for row in await connection.execute(query)]


async def read_members(connection: AsyncConnection, version_id: UUID) -> list[tuple[str, tuple[str, ...]]]:
    """Every leaf of the version, by code, with the codes of the nodes above it: level 2 first, the top last."""
    nodes, leaves = hierarchy_nodes, hierarchy_leaves
    query = select(nodes.c.id, nodes.c.node_code, nodes.c.parent_id).where(nodes.c.version_id == version_id)
    node = {row.id: row for row in await connection.execute(query)}
    paths: dict[UUID, tuple[str, ...]] = {}

    def path(node_id: UUID) -> tuple[str, ...]:
        if node_id not in paths:
            found = node[node_id]
            above = () if found.parent_id is None else path(found.parent_id)  # at most 7 levels up
            paths[node_id] = (found.node_code, *above)
        return paths[node_id]

    found = select(leaves.c.member_code, leaves.c.node_id).where(leaves.c.version_id == version_id)
    rows = await connection.execute(found.order_by(leaves.c.member_code))
    return [(row.member_code, path(row.node_id)) for row in rows]


async def read_lines(
    connection: AsyncConnection, version_id: UUID, members: Collection[str], node_codes: Collection[str]
) -> tuple[dict[str, dict[int, str]], dict[str, dict[int, str]]]:
    """The nodes above these members, and those from these nodes up: level to code, by code. One that the version does
    not have is left out."""
    nodes, leaves = hierarchy_nodes, hierarchy_leaves
    columns = (nodes.c.level, nodes.c.node_code, nodes.c.parent_id)
    of_member = (leaves.c.tenant_id == nodes.c.tenant_id) & (leaves.c.node_id == nodes.c.id)
    named = union_all(
        select(literal(True).label("member"), leaves.c.member_code.label("start"), *columns)
        .select_from(leaves.join(nodes, of_member))
        .where(leaves.c.version_id == version_id, leaves.c.member_code.in_(members)),
        select(literal(False), nodes.c.node_code, *columns).where(
            nodes.c.version_id == version_id, nodes.c.node_code.in_(node_codes)
        ),
    )
    line = select(named.subquery()).cte("line", recursive=True)
    line = line.union_all(select(line.c.member, line.c.start, *columns).where(nodes.c.id == line.c.parent_id))
    found: tuple[dict[str, dict[int, str]], dict[str, dict[int, str]]] = ({}, {})
    for row in await connection.execute(select(line)):
        found[0 if row.member else 1].setdefault(row.start, {})[row.level] = row.node_code
    return found


async def read_level_counts(connection: AsyncConnection, version_ids: Collection[UUID]) -> dict[UUID, int]:
    """How many levels each version has, the leaves' included."""
    levels = hierarchy_levels
    query = select(levels.c.version_id, func.max(levels.c.level).label("top")).where(
        levels.c.version_id.in_(version_ids)
    )
    return {row.version_id: row.top for row in await connection.execute(query.group_by(levels.c.version_id))}


async def read_node_names(connection: AsyncConnection, version_id: UUID, codes: Collection[str]) -> dict[str, str]:
    """The names of the version's nodes with these codes; a code is one node's within a version."""
    nodes = hierarchy_nodes
    query = select(nodes.c.node_code, nodes.c.name).where(
        nodes.c.version_id == version_id, nodes.c.node_code.in_(codes)
    )
    return {row.node_code: row.name for row in await connection.execute(query)}


async def read_member_names(connection: AsyncConnection, hierarchy: str, codes: Collection[str]) -> dict[str, str]:
    """The names today of the items, locations, customers or channels with these codes; one without a name is left
    out."""
    table, code = ENTITY_TABLES[_MEMBERS[hierarchy]]
    name = table.c.description if hierarchy == "product" else table.c.name
    rows = await connection.execute(select(table.c[code], name).where(table.c[code].in_(codes)))
    return {row[0]: row[1] for row in rows if row[1]}


async def read_item_units(connection: AsyncConnection, codes: Collection[str]) -> dict[str, str]:
    """The unit of measure today of the items with these codes; one without a unit is left out."""
    items, code = ENTITY_TABLES["items"]
    rows = await connection.execute(select(items.c[code], items.c.uom).where(items.c[code].in_(codes)))
    return {row[0]: row[1] for row in rows if row[1]}


async def read_node_page(
    connection: AsyncConnection, version_id: UUID, page: PageParams
) -> tuple[list[Node], str | None]:
    """The version's nodes, by code."""
    nodes, parent = hierarchy_nodes, hierarchy_nodes.alias("parent")
    above = (
        (parent.c.tenant_id == nodes.c.tenant_id)
        & (parent.c.version_id == nodes.c.version_id)
        & (parent.c.id == nodes.c.parent_id)
    )
    query = (
        select(nodes.c.node_code, nodes.c.name, nodes.c.level, parent.c.node_code.label("parent_code"))
        .select_from(nodes.outerjoin(parent, above))
        .where(nodes.c.version_id == version_id)
    )
    rows, cursor = await paginate(
        connection, query, [nodes.c.node_code], page, query_id=query_digest("catalog.nodes", str(version_id))
    )
    return [Node(row.node_code, row.name, row.level, row.parent_code) for row in rows], cursor


async def read_leaf_page(
    connection: AsyncConnection, version_id: UUID, page: PageParams
) -> tuple[list[Leaf], str | None]:
    """The version's leaves, by the code of their item, location, customer or channel."""
    leaves, nodes = hierarchy_leaves, hierarchy_nodes
    under = (
        (nodes.c.tenant_id == leaves.c.tenant_id)
        & (nodes.c.version_id == leaves.c.version_id)
        & (nodes.c.id == leaves.c.node_id)
    )
    query = (
        select(leaves.c.member_code, nodes.c.node_code)
        .select_from(leaves.join(nodes, under))
        .where(leaves.c.version_id == version_id)
    )
    rows, cursor = await paginate(
        connection, query, [leaves.c.member_code], page, query_id=query_digest("catalog.leaves", str(version_id))
    )
    return [Leaf(row.member_code, row.node_code) for row in rows], cursor
