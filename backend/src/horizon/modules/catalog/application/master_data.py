"""Loading and reading master data in the canonical shape."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.canonical.contracts import CONTRACTS, HIERARCHIES
from horizon.core.canonical.validation import arrow_schema, validate
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.catalog.domain.errors import InvalidDataset
from horizon.modules.catalog.domain.hierarchy import check_hierarchy
from horizon.modules.catalog.infrastructure.master_tables import (
    ENTITY_TABLES,
    insert_hierarchy_version,
    read_entities,
    read_hierarchy,
    upsert_entities,
)

HIERARCHY_DATASETS = ("hierarchy_levels", "hierarchy_nodes", "hierarchy_leaves")


@dataclass(frozen=True, slots=True)
class MasterDataLoad:
    rows: dict[str, int]  # rows written per entity dataset
    hierarchy_versions: dict[str, int]  # the version each loaded hierarchy got


async def load_master_data(
    unit_of_work: UnitOfWork, context: TenantContext, datasets: Mapping[str, pa.Table]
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
    split = {
        hierarchy: {name: _rows_of(datasets[name], hierarchy) for name in HIERARCHY_DATASETS}
        for hierarchy in HIERARCHIES
        if present and pc.any(pc.equal(datasets["hierarchy_levels"].column("hierarchy"), pa.scalar(hierarchy))).as_py()
    }
    for hierarchy, tables in split.items():
        check_hierarchy(hierarchy, *(tables[name].to_pylist() for name in HIERARCHY_DATASETS))

    rows: dict[str, int] = {}
    versions: dict[str, int] = {}
    async with unit_of_work.transaction(context) as connection:
        for name in ENTITY_TABLES:
            if name in datasets:
                rows[name] = await upsert_entities(connection, context.tenant_id, name, datasets[name])
        for hierarchy, tables in split.items():
            versions[hierarchy] = await insert_hierarchy_version(
                connection, context.tenant_id, hierarchy, *(tables[name] for name in HIERARCHY_DATASETS)
            )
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


def _rows_of(table: pa.Table, hierarchy: str) -> pa.Table:
    return table.filter(pc.equal(table.column("hierarchy"), pa.scalar(hierarchy)))
