"""Loading and reading master data in the canonical shape."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import pyarrow as pa
import pyarrow.compute as pc
from sqlalchemy.exc import DBAPIError

from horizon.core.canonical.contracts import CONTRACTS, HIERARCHIES
from horizon.core.canonical.validation import arrow_schema, validate
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.catalog.domain.errors import InvalidDataset, MasterDataRejected
from horizon.modules.catalog.domain.hierarchy import check_hierarchy
from horizon.modules.catalog.infrastructure.master_tables import (
    ENTITY_TABLES,
    insert_hierarchy_version,
    read_codes,
    read_entities,
    read_hierarchy,
    upsert_entities,
)

HIERARCHY_DATASETS = ("hierarchy_levels", "hierarchy_nodes", "hierarchy_leaves")


@dataclass(frozen=True, slots=True)
class MasterDataLoad:
    rows: dict[str, int]  # rows inserted or changed per entity dataset; identical rows are not rewritten
    hierarchy_versions: dict[str, int]  # each loaded hierarchy's version; an unchanged tree keeps its version


async def load_master_data(
    unit_of_work: UnitOfWork, context: TenantContext, datasets: Mapping[str, pa.Table], *, actor: Actor
) -> MasterDataLoad:
    """Upsert entities and add a new version of every hierarchy present, in one transaction.

    Every dataset must pass its canonical contract (InvalidDataset otherwise, with the report), and the
    hierarchy datasets come together or not at all.
    """
    unknown = set(datasets) - set(ENTITY_TABLES) - set(HIERARCHY_DATASETS)
    if unknown:
        raise ValueError(f"not master datasets: {sorted(unknown)}")
    present = set(HIERARCHY_DATASETS) & set(datasets)
    if present and present != set(HIERARCHY_DATASETS):
        raise ValueError(f"hierarchies need {list(HIERARCHY_DATASETS)} together")
    for name, table in datasets.items():
        report = validate(table, CONTRACTS[name])
        if not report.ok:
            raise InvalidDataset(f"{name} does not pass its contract", report)
    named = {value for name in present for value in datasets[name].column("hierarchy").unique().to_pylist()}
    split = {
        hierarchy: {name: _rows_of(datasets[name], hierarchy) for name in HIERARCHY_DATASETS}
        for hierarchy in HIERARCHIES
        if hierarchy in named  # a hierarchy named in any of the three, so none of its rows is dropped unchecked
    }
    for hierarchy, tables in split.items():
        check_hierarchy(
            hierarchy,
            tables["hierarchy_levels"].to_pylist(),
            tables["hierarchy_nodes"].to_pylist(),
            _leaves_per_node(tables["hierarchy_leaves"]),
        )

    rows: dict[str, int] = {}
    versions: dict[str, int] = {}
    added: dict[str, int] = {}
    try:
        async with unit_of_work.transaction(context) as connection:
            for name in ENTITY_TABLES:
                if name in datasets:
                    rows[name] = await upsert_entities(connection, context.tenant_id, name, datasets[name])
            for hierarchy, tables in split.items():
                versions[hierarchy], new = await insert_hierarchy_version(
                    connection, context.tenant_id, hierarchy, *(tables[name] for name in HIERARCHY_DATASETS)
                )
                if new:
                    added[f"{hierarchy}_hierarchy_version"] = versions[hierarchy]
            changed = {name: count for name, count in rows.items() if count} | added
            if changed:
                target = ("tenant", context.tenant_id)
                await record(connection, context.tenant_id, actor, "master_data.loaded", target=target, details=changed)
    except DBAPIError as error:
        # The driver's message and DETAIL can quote the failing row, which is the tenant's data: keep the code.
        orig = error.orig
        raise MasterDataRejected(getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)) from None
    return MasterDataLoad(rows, versions)


async def read_master_data(unit_of_work: UnitOfWork, context: TenantContext) -> dict[str, pa.Table]:
    """Every master dataset of the tenant in its contract's shape: active entities, latest hierarchy versions."""
    async with unit_of_work.transaction(context) as connection:
        result = {name: await read_entities(connection, name) for name in ENTITY_TABLES}
        found = [await read_hierarchy(connection, hierarchy) for hierarchy in HIERARCHIES]
    parts: dict[str, list[pa.Table]] = {name: [] for name in HIERARCHY_DATASETS}
    for version in found:
        if version is not None:
            _, *tables = version
            for name, table in zip(HIERARCHY_DATASETS, tables, strict=True):
                parts[name].append(table)
    for name, tables in parts.items():
        result[name] = pa.concat_tables(tables) if tables else arrow_schema(CONTRACTS[name]).empty_table()
    return result


async def read_known_codes(
    unit_of_work: UnitOfWork, context: TenantContext, *, active_only: bool = False
) -> dict[str, pa.StringArray]:
    """The codes in the tenant's master data by key column (`item_code`, …), inactive entities included unless
    `active_only`. A dataset without any is an empty array."""
    async with unit_of_work.transaction(context) as connection:
        return {
            code: await read_codes(connection, name, active_only=active_only)
            for name, (_, code) in ENTITY_TABLES.items()
        }


def _leaves_per_node(leaves: pa.Table) -> dict[str, int]:
    counts = leaves.group_by("node_code", use_threads=False).aggregate([("member_code", "count")])
    return {str(row["node_code"]): int(row["member_code_count"]) for row in counts.to_pylist()}  # one row per node


def _rows_of(table: pa.Table, hierarchy: str) -> pa.Table:
    return table.filter(pc.equal(table.column("hierarchy"), pa.scalar(hierarchy)))
