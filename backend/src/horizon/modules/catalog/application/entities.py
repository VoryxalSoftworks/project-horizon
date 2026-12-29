"""Items, locations, customers and channels one at a time: created, changed, made inactive and read, now or as of a
time (02-data-platform §2.5; #81). A change writes the same row and history as a load of one row would."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from uuid import UUID

import pyarrow as pa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.canonical.contracts import CONTRACTS
from horizon.core.canonical.validation import arrow_schema
from horizon.core.data_scope import current_scope
from horizon.core.http.pagination import PageParams
from horizon.core.http.preconditions import Precondition
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.catalog.application.master_data import check_contract, rejected
from horizon.modules.catalog.domain.entities import EntityRecord, EntityVersion
from horizon.modules.catalog.domain.errors import EntityExists, EntityNotFound
from horizon.modules.catalog.infrastructure import entity_reads
from horizon.modules.catalog.infrastructure.hierarchy_scopes import items_inside
from horizon.modules.catalog.infrastructure.master_tables import ENTITY_TABLES, deactivate_entities, upsert_entities

MONEY = ("unit_cost", "unit_price")  # of an item
Row = Mapping[str, object]  # one row in its dataset's contract shape; `attributes` as JSON text


def _target(dataset: str, entity_id: UUID) -> tuple[str, UUID]:
    return dataset.removesuffix("s"), entity_id  # the audit target: ("item", id)


def _one_row(dataset: str, row: Row) -> pa.Table:
    table = pa.Table.from_pylist([dict(row)], schema=arrow_schema(CONTRACTS[dataset]))
    check_contract(dataset, table)
    return table


async def create_entity_in(
    connection: AsyncConnection, context: TenantContext, dataset: str, row: Row, *, actor: Actor
) -> UUID:
    """Add an entity in the caller's transaction and return its id. Raises EntityExists for a code the tenant has,
    placeholder or inactive included, and InvalidDataset, InvalidAttributes or MasterDataRejected."""
    rows = _one_row(dataset, row)
    _, code = ENTITY_TABLES[dataset]
    try:
        # One statement decides: of two requests for one code, the second finds it taken.
        if not await upsert_entities(connection, context.tenant_id, dataset, rows, only_new=True):
            raise EntityExists(f"this {code} is already in master data: change it instead")
    except DBAPIError as error:
        raise rejected(error) from None
    found, _ = await entity_reads.read_entity_page(
        connection, dataset, PageParams(1, None), code=str(row[code]), active=None, as_of=None
    )
    entity_id = found[0].id
    await record(connection, context.tenant_id, actor, "master_data.created", target=_target(dataset, entity_id))
    return entity_id


async def replace_entity(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    dataset: str,
    entity_id: UUID,
    values: Row,
    *,
    expected: Precondition,
    actor: Actor,
) -> EntityRecord:
    """Replace everything but the code, and make the entity active and no placeholder, as a load does. `values` that
    change nothing leave no version and no event. Raises EntityNotFound, PreconditionFailed, InvalidDataset,
    InvalidAttributes or MasterDataRejected."""
    _, code = ENTITY_TABLES[dataset]
    try:
        async with unit_of_work.transaction(context) as connection:
            await entity_reads.lock_entity(connection, dataset, entity_id)
            before = await _existing(connection, dataset, entity_id)
            expected.check(before.tag)
            rows = _one_row(dataset, {**values, code: before.values[code]})
            if not await upsert_entities(connection, context.tenant_id, dataset, rows):
                return before
            after = await _existing(connection, dataset, entity_id)
            changed = [name for name, value in after.values.items() if value != before.values[name]]
            changed += ["active"] if after.active != before.active else []
            changed += ["placeholder"] if after.placeholder != before.placeholder else []
            await record(
                connection,
                context.tenant_id,
                actor,
                "master_data.updated",
                target=_target(dataset, entity_id),
                details={"changed": ", ".join(changed)},  # columns, never their values
            )
            return after
    except DBAPIError as error:
        raise rejected(error) from None


async def deactivate_entity(
    unit_of_work: UnitOfWork, context: TenantContext, dataset: str, entity_id: UUID, *, actor: Actor
) -> None:
    """Make the entity inactive: master data is never deleted. Doing it again changes nothing."""
    try:
        async with unit_of_work.transaction(context) as connection:
            await _existing(connection, dataset, entity_id)
            if await deactivate_entities(connection, dataset, [entity_id]):
                target = _target(dataset, entity_id)
                await record(connection, context.tenant_id, actor, "master_data.deactivated", target=target)
    except DBAPIError as error:
        raise rejected(error) from None


async def get_entity(
    unit_of_work: UnitOfWork, context: TenantContext, dataset: str, entity_id: UUID, *, as_of: datetime | None
) -> EntityRecord:
    """The entity now, or as it was at `as_of`. Raises EntityNotFound, also when it did not exist by then."""
    async with unit_of_work.transaction(context) as connection:
        (found,) = await _shown(connection, dataset, [await _existing(connection, dataset, entity_id, as_of=as_of)])
        return found


async def list_entities(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    dataset: str,
    page: PageParams,
    *,
    code: str | None,
    active: bool | None,
    as_of: datetime | None,
) -> tuple[list[EntityRecord], str | None]:
    async with unit_of_work.transaction(context) as connection:
        found, cursor = await entity_reads.read_entity_page(
            connection, dataset, page, code=code, active=active, as_of=as_of
        )
        return await _shown(connection, dataset, found), cursor


async def list_entity_versions(
    unit_of_work: UnitOfWork, context: TenantContext, dataset: str, entity_id: UUID, page: PageParams
) -> tuple[list[EntityVersion], str | None]:
    async with unit_of_work.transaction(context) as connection:
        await _existing(connection, dataset, entity_id)
        versions, cursor = await entity_reads.read_entity_versions(connection, dataset, entity_id, page)
        shown = await _shown(connection, dataset, [version.record for version in versions])
        return [replace(version, record=one) for version, one in zip(versions, shown, strict=True)], cursor


async def _shown(connection: AsyncConnection, dataset: str, found: Sequence[EntityRecord]) -> list[EntityRecord]:
    """As the caller sees them: everyone sees master data, but what an item costs only who has it in their scope."""
    if dataset != "items" or current_scope() is None:
        return list(found)
    own = await items_inside(connection, {str(one.values["item_code"]) for one in found})
    hidden = dict.fromkeys(MONEY)
    return [one if one.values["item_code"] in own else replace(one, values={**one.values, **hidden}) for one in found]


async def _existing(
    connection: AsyncConnection, dataset: str, entity_id: UUID, *, as_of: datetime | None = None
) -> EntityRecord:
    found = await entity_reads.read_entity(connection, dataset, entity_id, as_of=as_of)
    if found is None:
        raise EntityNotFound(f"no such {dataset.removesuffix('s')}" + ("" if as_of is None else " at that time"))
    return found
