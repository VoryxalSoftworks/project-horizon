"""The tenant's hierarchies: a changed tree is a new version, and every version can be read (01-domain-model §5)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from uuid import UUID

import pyarrow as pa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.canonical.validation import arrow_schema
from horizon.core.http.pagination import PageParams
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.catalog.application.master_data import (
    HIERARCHY_DATASETS,
    check_contract,
    check_trees,
    rejected,
)
from horizon.modules.catalog.domain.errors import HierarchyVersionConflict, HierarchyVersionNotFound
from horizon.modules.catalog.domain.hierarchy_versions import HierarchyVersion, Leaf, Level, Node
from horizon.modules.catalog.infrastructure import hierarchy_reads
from horizon.modules.catalog.infrastructure.master_tables import insert_hierarchy_version, lock_hierarchy


async def add_hierarchy_version_in(
    connection: AsyncConnection,
    context: TenantContext,
    hierarchy: str,
    levels: Sequence[Level],
    nodes: Sequence[Node],
    leaves: Sequence[Leaf],
    *,
    base_version: int,
    actor: Actor,
) -> tuple[int, bool]:
    """Make the whole tree the hierarchy's next version, in the caller's transaction. `base_version` is the version it
    was made from (0: the hierarchy has none yet). Returns the version's number and whether this call added it: a tree
    equal to the latest version keeps that one. Raises InvalidDataset, InvalidHierarchy, HierarchyVersionConflict or
    MasterDataRejected."""
    rows: dict[str, list[dict[str, object]]] = {
        "hierarchy_levels": [{"level": level.level, "level_name": level.name} for level in levels],
        "hierarchy_nodes": [
            {"level": n.level, "node_code": n.node_code, "node_name": n.name, "parent_code": n.parent_code}
            for n in nodes
        ],
        "hierarchy_leaves": [{"member_code": leaf.member_code, "node_code": leaf.node_code} for leaf in leaves],
    }
    datasets = {}
    for name in HIERARCHY_DATASETS:
        named = [{"hierarchy": hierarchy, **row} for row in rows[name]]
        datasets[name] = pa.Table.from_pylist(named, schema=arrow_schema(CONTRACTS[name]))
        check_contract(name, datasets[name])
    check_trees(datasets)
    try:
        await lock_hierarchy(connection, context.tenant_id, hierarchy)  # no other version is added until the commit
        latest = await hierarchy_reads.latest_version(connection, hierarchy)
        if latest != base_version:
            raise HierarchyVersionConflict(f"the latest version is {latest}, not {base_version}: start from it")
        version, added = await insert_hierarchy_version(
            connection, context.tenant_id, hierarchy, *(datasets[name] for name in HIERARCHY_DATASETS)
        )
    except DBAPIError as error:
        raise rejected(error) from None
    if added:
        details = {"version": version, "levels": len(levels), "nodes": len(nodes), "leaves": len(leaves)}
        target = ("hierarchy", hierarchy)
        await record(connection, context.tenant_id, actor, "hierarchy.version_added", target=target, details=details)
    return version, added


async def list_hierarchies(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[HierarchyVersion], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await hierarchy_reads.read_latest_page(connection, page)


async def list_hierarchy_versions(
    unit_of_work: UnitOfWork, context: TenantContext, hierarchy: str, page: PageParams
) -> tuple[list[HierarchyVersion], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await hierarchy_reads.read_version_page(connection, hierarchy, page)


async def get_hierarchy_version(
    unit_of_work: UnitOfWork, context: TenantContext, hierarchy: str, version: int
) -> tuple[HierarchyVersion, list[Level]]:
    async with unit_of_work.transaction(context) as connection:
        version_id, found = await _existing(connection, hierarchy, version)
        return found, await hierarchy_reads.read_levels(connection, version_id)


async def list_nodes(
    unit_of_work: UnitOfWork, context: TenantContext, hierarchy: str, version: int, page: PageParams
) -> tuple[list[Node], str | None]:
    return await _page(unit_of_work, context, hierarchy, version, page, hierarchy_reads.read_node_page)


async def list_leaves(
    unit_of_work: UnitOfWork, context: TenantContext, hierarchy: str, version: int, page: PageParams
) -> tuple[list[Leaf], str | None]:
    return await _page(unit_of_work, context, hierarchy, version, page, hierarchy_reads.read_leaf_page)


async def _page[T](
    unit_of_work: UnitOfWork,
    context: TenantContext,
    hierarchy: str,
    version: int,
    page: PageParams,
    read: Callable[[AsyncConnection, UUID, PageParams], Awaitable[tuple[list[T], str | None]]],
) -> tuple[list[T], str | None]:
    async with unit_of_work.transaction(context) as connection:
        version_id, _ = await _existing(connection, hierarchy, version)
        return await read(connection, version_id, page)


async def _existing(connection: AsyncConnection, hierarchy: str, version: int) -> tuple[UUID, HierarchyVersion]:
    found = await hierarchy_reads.find_version(connection, hierarchy, version)
    if found is None:
        raise HierarchyVersionNotFound("the hierarchy has no such version")
    return found
