"""Writing the copies that were asked for (issue #145): the worker's side. A copy is written whole in one transaction,
under a lock on its row, so a repeated attempt finds it done and a lost one can add nothing to it."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.catalog import api as catalog
from horizon.modules.planning.api import ItemDemand, ItemsOfPlan
from horizon.modules.suppliers.application.shares import COPY
from horizon.modules.suppliers.domain.suppliers import Copy, CopyLine, CopyStatus, Share, ShareItem
from horizon.modules.suppliers.infrastructure import tables

logger = logging.getLogger("horizon.suppliers")

OUTDATED, FAILED = "supplier_copy_outdated", "preparation_failed"  # why a copy failed
# The plan's numbers of the share's items.
ReadPlan = Callable[[TenantContext, Copy, Share, Sequence[ShareItem]], Awaitable[ItemsOfPlan]]


async def prepare_next(unit_of_work: UnitOfWork, context: TenantContext, read_plan: ReadPlan, *, actor: Actor) -> bool:
    """Write the oldest copy that waits, or delete the numbers of an old one. Whether there may be more to do."""
    async with unit_of_work.transaction(context) as connection:
        copy = await tables.next_preparing(connection)
        if copy is None:
            return await tables.delete_old_lines(connection) > 0
        await tables.mark_tried(connection, copy.id)
        share = await tables.get_share(connection, copy.share_id)
        items = await tables.read_items(connection, copy.share_id)
    if share is None or share.revision != copy.share_revision or share.ended_at is not None:
        await _fail(unit_of_work, context, copy, OUTDATED, actor)
        return True
    plan = await read_plan(context, copy, share, items)
    rows = [row async for row in plan.rows]  # at most MAX_LINES
    async with unit_of_work.transaction(context) as connection:
        if not await tables.still_preparing(connection, copy.id):
            return True  # replaced or withdrawn meanwhile, or done by an attempt that was given up for lost
        lines = await _lines(connection, rows, items)
        there = {row.item_code for row in rows}
        await tables.insert_lines(connection, context.tenant_id, copy.id, lines)
        await tables.finish_copy(
            connection,
            copy.id,
            status=CopyStatus.READY.value,
            starts=plan.starts,
            lines=len(lines),
            missing=[item.item_code for item in items if item.item_code not in there],
            missing_locations=sorted(set(share.locations or ()) - plan.locations),
        )
    logger.info("supplier copy prepared", extra={"copy_id": str(copy.id), "lines": len(lines)})
    return True


async def give_up(unit_of_work: UnitOfWork, context: TenantContext, *, actor: Actor) -> None:
    """The oldest copy that waits could not be prepared in all its attempts: it fails, and the next has its turn. One
    that no worker has begun with stays: the one that failed was closed meanwhile, or every worker was busy."""
    async with unit_of_work.transaction(context) as connection:
        copy = await tables.next_preparing(connection, tried=True)
    if copy is not None:
        await _fail(unit_of_work, context, copy, FAILED, actor)


async def _fail(unit_of_work: UnitOfWork, context: TenantContext, copy: Copy, code: str, actor: Actor) -> None:
    async with unit_of_work.transaction(context) as connection:
        if not await tables.still_preparing(connection, copy.id):
            return
        await tables.finish_copy(connection, copy.id, status=CopyStatus.FAILED.value, error_code=code)
        details = {"supplier_id": str(copy.supplier_id), "error_code": code}
        await record(
            connection, context.tenant_id, actor, "supplier_copy.failed", target=(COPY, copy.id), details=details
        )


async def _lines(connection: AsyncConnection, rows: Sequence[ItemDemand], items: Sequence[ShareItem]) -> list[CopyLine]:
    """With the names of today: the supplier sees them, and a price or another attribute never."""
    codes = sorted({row.item_code for row in rows})
    places = sorted({row.location_code for row in rows if row.location_code is not None})
    names = await catalog.read_member_names_in(connection, "product", codes) if codes else {}
    units = await catalog.read_item_units_in(connection, codes) if codes else {}
    locations = await catalog.read_member_names_in(connection, "location", places) if places else {}
    own = {item.item_code: item.own_code for item in items}
    return [
        CopyLine(
            place=place,
            item_code=row.item_code,
            own_code=own[row.item_code],
            description=names.get(row.item_code),
            unit=units.get(row.item_code),
            location_code=row.location_code,
            location_name=None if row.location_code is None else locations.get(row.location_code),
            quantities=row.demand,
        )
        for place, row in enumerate(rows, start=1)
    ]
