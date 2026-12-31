"""Loading and reading master data in the canonical shape."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from uuid import UUID

import pyarrow as pa
import pyarrow.compute as pc
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import CONTRACTS, HIERARCHIES
from horizon.core.canonical.validation import arrow_schema, validate
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.catalog.domain.errors import InvalidDataset, MasterDataRejected
from horizon.modules.catalog.domain.hierarchy import check_hierarchy
from horizon.modules.catalog.infrastructure.item_locations_table import item_locations
from horizon.modules.catalog.infrastructure.master_tables import (
    ENTITY_TABLES,
    add_placeholders,
    any_master_data,
    deactivate_missing,
    insert_hierarchy_version,
    lock_entities,
    lock_hierarchies,
    missing_codes,
    read_codes,
    read_ended_items,
    read_entities,
    read_hierarchy,
    read_launched_items,
    read_places,
    unknown_location_codes,
    upsert_entities,
)
from horizon.modules.catalog.infrastructure.master_tables import read_unit_costs as read_costs
from horizon.modules.catalog.infrastructure.unit_conversions_table import read_factors, read_units, unit_conversions
from horizon.modules.catalog.infrastructure.versioned_dataset import VersionedDataset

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
        check_contract(name, table)
    split = check_trees(datasets) if present else {}

    rows: dict[str, int] = {}
    versions: dict[str, int] = {}
    added: dict[str, int] = {}
    try:
        async with unit_of_work.transaction(context) as connection:
            for name in ENTITY_TABLES:
                if name in datasets:
                    await lock_entities(connection, context.tenant_id, name)  # as a full load and placeholders do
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
        raise rejected(error) from None
    return MasterDataLoad(rows, versions)


async def lock_master_data_in(connection: AsyncConnection, context: TenantContext, dataset: str) -> None:
    """Hold the dataset for one full load until the caller's transaction ends. Take it before deciding whether
    the load still has to run."""
    await lock_entities(connection, context.tenant_id, dataset)


async def replace_master_data_in(
    connection: AsyncConnection,
    context: TenantContext,
    dataset: str,
    rows: pa.Table,
    *,
    batch_id: UUID,
    actor: Actor,
) -> None:
    """A full load of one entity dataset, in the caller's transaction, under `lock_master_data_in`: upsert every
    row, and mark the active codes that are not among them inactive. Each entity that changes gets a history row
    with `batch_id`. Raises InvalidDataset, InvalidAttributes or MasterDataRejected."""
    check_contract(dataset, rows)
    try:
        written = await upsert_entities(connection, context.tenant_id, dataset, rows, batch_id=batch_id)
        deactivated = await deactivate_missing(connection, dataset, rows, batch_id=batch_id)
    except DBAPIError as error:
        raise rejected(error) from None
    details: dict[str, str | int | None] = {dataset: written, "deactivated": deactivated}
    await record(
        connection, context.tenant_id, actor, "master_data.loaded", target=("batch", batch_id), details=details
    )


async def replace_item_locations_in(
    connection: AsyncConnection,
    context: TenantContext,
    rows: pa.Table,
    *,
    batch_id: UUID,
    placeholders: Mapping[str, int],
    actor: Actor,
) -> None:
    """A full load of the item-locations, in the caller's transaction, under `lock_master_data_in`: a version of every
    one that changed, and an inactive one of every one that is not among `rows`. The audit event also names the
    `placeholders` the caller added for it, by dataset. Raises InvalidDataset or MasterDataRejected."""
    await _replace_versions(connection, context, item_locations, rows, batch_id, placeholders, actor)


async def replace_unit_conversions_in(
    connection: AsyncConnection,
    context: TenantContext,
    rows: pa.Table,
    *,
    batch_id: UUID,
    placeholders: Mapping[str, int],
    actor: Actor,
) -> None:
    """The same for the unit conversions."""
    await _replace_versions(connection, context, unit_conversions, rows, batch_id, placeholders, actor)


async def _replace_versions(
    connection: AsyncConnection,
    context: TenantContext,
    dataset: VersionedDataset,
    rows: pa.Table,
    batch_id: UUID,
    placeholders: Mapping[str, int],
    actor: Actor,
) -> None:
    check_contract(dataset.name, rows)
    try:
        written, deactivated = await dataset.replace(connection, context.tenant_id, rows, batch_id=batch_id)
    except DBAPIError as error:
        raise rejected(error) from None
    details: dict[str, str | int | None] = {dataset.name: written, "deactivated": deactivated}
    details |= {f"placeholders_{name}": count for name, count in placeholders.items()}
    await record(
        connection, context.tenant_id, actor, "master_data.loaded", target=("batch", batch_id), details=details
    )


async def read_item_locations(unit_of_work: UnitOfWork, context: TenantContext, *, before: datetime) -> pa.Table:
    """The tenant's item-locations as its last load before `before` left them, in the contract's shape. The same
    whenever it is asked."""
    async with unit_of_work.transaction(context) as connection:
        return await item_locations.read(connection, context.tenant_id, before)


async def read_unit_factors(
    unit_of_work: UnitOfWork, context: TenantContext, units: Sequence[str], *, before: datetime
) -> pa.Table:
    """What one of an item's own unit is in each of `units`: `item_code`, `unit` and `factor`, by the conversions as
    the last load before `before` left them. 1 for its own unit; else the row from its unit; else the inverse of the
    row to it. An item without any of these has no row for the unit, and neither has a placeholder, whose unit nobody
    gave: a caller must not take it as zero."""
    async with unit_of_work.transaction(context) as connection:
        return await read_factors(connection, context.tenant_id, units, before)


async def read_item_units_in(connection: AsyncConnection, codes: Sequence[str]) -> dict[str, str]:
    """The unit of measure of each of these items. A code that nobody described in master data is not there."""
    return await read_units(connection, codes)


async def find_missing_codes(
    unit_of_work: UnitOfWork, context: TenantContext, codes: Mapping[str, list[str]]
) -> dict[str, list[str]]:
    """The codes, by key column (`item_code`, …), that the tenant's master data has no row for, placeholders
    included; a dataset with no entities lacks none. Columns that are no entity's code are left out. Takes no
    lock, in its own transaction: codes are never removed from master data, so a code found here is a candidate
    that `add_placeholders_in` checks again, and a code not found here never goes missing later."""
    found: dict[str, list[str]] = {}
    async with unit_of_work.transaction(context) as connection:
        for dataset, (_, code) in ENTITY_TABLES.items():
            if codes.get(code):
                missing = await missing_codes(connection, dataset, codes[code])
                if missing:
                    found[code] = missing
    return found


async def add_placeholders_in(
    connection: AsyncConnection, context: TenantContext, candidates: Mapping[str, list[str]], *, batch_id: UUID
) -> dict[str, int]:
    """Placeholders for the candidates of `find_missing_codes` that master data still lacks, in the caller's
    transaction. A dataset with candidates is held as `lock_master_data_in` holds it, so a load and this never
    interleave; one without is not held. Returns how many each dataset got, for the datasets that got any."""
    added: dict[str, int] = {}
    for dataset, (_, code) in ENTITY_TABLES.items():  # one order of locks for every caller
        if not candidates.get(code):
            continue
        await lock_entities(connection, context.tenant_id, dataset)
        missing = await missing_codes(connection, dataset, candidates[code])  # as of the lock
        count = await add_placeholders(connection, context.tenant_id, dataset, missing, batch_id=batch_id)
        if count:
            added[dataset] = count
    return added


async def lock_hierarchies_in(connection: AsyncConnection, context: TenantContext) -> None:
    """Hold the tenant's hierarchies for one load of levels, nodes and leaves until the caller's transaction
    ends. Take it before deciding which batches still have to load."""
    await lock_hierarchies(connection, context.tenant_id)


async def replace_hierarchies_in(
    connection: AsyncConnection,
    context: TenantContext,
    datasets: Mapping[str, pa.Table],
    *,
    batch_ids: Mapping[str, UUID],
    batch_id: UUID,
    actor: Actor,
) -> dict[str, int]:
    """Load levels, nodes and leaves together, in the caller's transaction, under `lock_hierarchies_in`: a new
    version of every hierarchy they name, each checked as a whole tree (an unchanged tree keeps its version).
    `batch_ids` names the batch each dataset came from, and the audit event goes to `batch_id`. Returns each
    hierarchy's version. Raises InvalidDataset, InvalidHierarchy or MasterDataRejected."""
    if set(datasets) != set(HIERARCHY_DATASETS):
        raise ValueError(f"hierarchies need {list(HIERARCHY_DATASETS)} together")
    for name, table in datasets.items():
        check_contract(name, table)
    versions: dict[str, int] = {}
    try:
        for hierarchy, tables in check_trees(datasets).items():
            versions[hierarchy], _ = await insert_hierarchy_version(
                connection, context.tenant_id, hierarchy, *(tables[name] for name in HIERARCHY_DATASETS)
            )
    except DBAPIError as error:
        raise rejected(error) from None
    details: dict[str, str | int | None] = {name: str(batch_ids[name]) for name in HIERARCHY_DATASETS}
    details |= {f"{hierarchy}_hierarchy_version": version for hierarchy, version in versions.items()}
    await record(
        connection, context.tenant_id, actor, "master_data.loaded", target=("batch", batch_id), details=details
    )
    return versions


def check_trees(datasets: Mapping[str, pa.Table]) -> dict[str, dict[str, pa.Table]]:
    """Levels, nodes and leaves split per hierarchy, each checked as one tree (InvalidHierarchy otherwise)."""
    named = {value for name in HIERARCHY_DATASETS for value in datasets[name].column("hierarchy").unique().to_pylist()}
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
    return split


def check_contract(name: str, table: pa.Table) -> None:
    report = validate(table, CONTRACTS[name])
    if not report.ok:
        # Columns and rules only: a value is the tenant's data.
        broken = ", ".join(dict.fromkeys(f"{v.column or 'key'} ({v.rule})" for v in report.violations))
        raise InvalidDataset(f"{name} does not pass its contract: {broken}", report)


def rejected(error: DBAPIError) -> MasterDataRejected:
    # The driver's message and DETAIL can quote the failing row, which is the tenant's data: keep the code.
    orig = error.orig
    return MasterDataRejected(getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None))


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


async def unknown_location_codes_in(connection: AsyncConnection, codes: Sequence[str]) -> list[str]:
    """The codes, in code order, that no location of the tenant bound to `connection` has (placeholders count as
    known). In the caller's transaction, so a check and what it guards commit together."""
    return await unknown_location_codes(connection, list(codes))


async def read_location_places(
    unit_of_work: UnitOfWork, context: TenantContext
) -> dict[str, tuple[str | None, str | None]]:
    """The state (UF) and IBGE municipality code of each location that has either, by location code."""
    async with unit_of_work.transaction(context) as connection:
        return await read_places(connection)


async def read_items_no_longer_sold(unit_of_work: UnitOfWork, context: TenantContext, as_of: date) -> pa.Table:
    """The tenant's items that were no longer sold at `as_of`: `item_code`, and `last_day_sold` or null. An item is no
    longer sold when its `end_date` has passed, when it is inactive (missing from the last full load), or when it is
    discontinued without a date. One that is discontinued from a later day on is still sold."""
    async with unit_of_work.transaction(context) as connection:
        return await read_ended_items(connection, as_of)


async def read_items_launched_after(unit_of_work: UnitOfWork, context: TenantContext, day: date) -> pa.Table:
    """The tenant's items with a `launch_date` after `day`: `item_code` and `launch_date`, inactive items included."""
    async with unit_of_work.transaction(context) as connection:
        return await read_launched_items(connection, day)


async def read_unit_costs(unit_of_work: UnitOfWork, context: TenantContext, *, before: datetime) -> pa.Table:
    """The cost of one unit of each item that had one just before `before`: `item_code` and `unit_cost`. The same
    whenever it is asked."""
    async with unit_of_work.transaction(context) as connection:
        return await read_costs(connection, context.tenant_id, before)


async def has_master_data(unit_of_work: UnitOfWork, context: TenantContext) -> bool:
    """Whether the tenant has any entity, inactive ones and placeholders included, or any hierarchy: loaded from a
    file or typed in."""
    async with unit_of_work.transaction(context) as connection:
        return await any_master_data(connection)


async def read_known_codes(
    unit_of_work: UnitOfWork, context: TenantContext, *, active_only: bool = False
) -> dict[str, pa.StringArray]:
    """The codes in the tenant's master data by key column (`item_code`, …), inactive entities included unless
    `active_only`. Placeholders are not among them: a fact naming one still names an unknown code. A dataset
    without any is an empty array."""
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
