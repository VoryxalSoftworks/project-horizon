"""The caller's data scope in PostgreSQL (issue #562), for tables of items and locations that no plan has: by the newest
hierarchy versions. Every function runs inside a tenant transaction."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from uuid import UUID

from sqlalchemy import ColumnElement, Select, false, select
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.data_scope import Dimension, Limit, current_scope
from horizon.modules.catalog.infrastructure.hierarchy_reads import read_latest, read_lines
from horizon.modules.catalog.infrastructure.master_tables import hierarchy_leaves, hierarchy_nodes


async def conditions_inside(
    connection: AsyncConnection, columns: Mapping[Dimension, ColumnElement[str]]
) -> list[ColumnElement[bool]]:
    """What a row has to pass to be inside the caller's scope; none for a caller without one. `columns` has the table's
    column with the members of each hierarchy: a scope with another one, such as a customer, sees no row."""
    scope = current_scope()
    if scope is None:
        return []
    newest = await _newest(connection, scope.above_members)
    found: list[ColumnElement[bool]] = []
    for one in scope.limits:
        column = columns.get(one.hierarchy)
        if column is None:
            found.append(false())
        elif one.level == 1:
            found.append(column.in_(one.codes))
        elif one.hierarchy in newest:
            found.append(column.in_(_members_under(newest[one.hierarchy], one)))
        else:
            found.append(false())
    return found


async def all_inside(connection: AsyncConnection, codes: Mapping[Dimension, Collection[str]]) -> bool:
    """Whether all of these members are inside the caller's scope. A hierarchy that the scope limits and `codes` does
    not have is outside: what is asked about is then of any of its members."""
    scope = current_scope()
    if scope is None:
        return True
    newest = await _newest(connection, scope.above_members)
    for one in scope.limits:
        asked = codes.get(one.hierarchy)
        if asked is None or await _inside(connection, newest, one, asked) != set(asked):
            return False
    return True


async def items_inside(connection: AsyncConnection, codes: Collection[str]) -> set[str]:
    """Those of these items that the caller's scope has, wherever they are."""
    scope = current_scope()
    limits = [] if scope is None else [one for one in scope.limits if one.hierarchy is Dimension.PRODUCT]
    newest = await _newest(connection, [one.hierarchy for one in limits if one.level > 1])
    found = set(codes)
    for one in limits:
        found &= await _inside(connection, newest, one, found)
    return found


async def _inside(
    connection: AsyncConnection, newest: Mapping[Dimension, UUID], limit: Limit, codes: Collection[str]
) -> set[str]:
    if limit.level == 1:
        return set(codes) & set(limit.codes)
    if limit.hierarchy not in newest:
        return set()
    above, _ = await read_lines(connection, newest[limit.hierarchy], codes, ())
    return {code for code in codes if above.get(code, {}).get(limit.level) in limit.codes}


async def _newest(connection: AsyncConnection, wanted: Collection[Dimension]) -> dict[Dimension, UUID]:
    latest = await read_latest(connection) if wanted else {}
    return {one: latest[one.value][0] for one in wanted if one.value in latest}


def _members_under(version_id: UUID, limit: Limit) -> Select[tuple[str]]:
    nodes, leaves = hierarchy_nodes, hierarchy_leaves
    under = (
        select(nodes.c.tenant_id, nodes.c.id)
        .where(nodes.c.version_id == version_id, nodes.c.level == limit.level, nodes.c.node_code.in_(limit.codes))
        .cte("under", recursive=True)
    )
    below = (nodes.c.tenant_id == under.c.tenant_id) & (nodes.c.parent_id == under.c.id)
    under = under.union_all(
        select(nodes.c.tenant_id, nodes.c.id).join(under, below).where(nodes.c.version_id == version_id)
    )
    of_node = (leaves.c.tenant_id == under.c.tenant_id) & (leaves.c.node_id == under.c.id)
    return select(leaves.c.member_code).join(under, of_node).where(leaves.c.version_id == version_id)
