"""Purchase suggestions, the decisions on them and their releases to the ERP (06-inventory-optimization §6, issue #46):
the API's side. No numpy: its image has none.

Everything that changes a suggestion happens under the tenant's lock, after which the suggestions are read again. So a
decision is on what the caller saw, or it is refused whole, and two releases never take the same one.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Generator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime
from uuid import UUID

import pyarrow as pa
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.data_scope import current_scope
from horizon.core.http.data_scope import OutsideDataScope
from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.inventory.domain.errors import (
    CalculationNotFound,
    CalculationRunning,
    NothingToRelease,
    RecommendationChanged,
    RecommendationNotFound,
    ReleaseNotFound,
)
from horizon.modules.inventory.domain.recommendations import (
    MAX_RELEASED,
    Calculation,
    Recommendation,
    RejectionReason,
    Release,
    Seen,
    State,
    check_quantity,
)
from horizon.modules.inventory.infrastructure import recommendations_table as table

CALCULATION, RECOMMENDATION, RELEASE = (
    "replenishment_calculation",
    "recommendation",
    "purchase_release",
)  # audit targets
FindPlan = Callable[[TenantContext, UUID], Awaitable[tuple[UUID, int]]]  # a plan's run and last edit


async def running(unit_of_work: UnitOfWork, context: TenantContext) -> UUID | None:
    async with unit_of_work.transaction(context) as connection:
        return await table.running_calculation(connection)


async def request_calculation_in(
    connection: AsyncConnection,
    context: TenantContext,
    plan_version_id: UUID,
    run_id: UUID,
    edits_seq: int,
    *,
    actor: audit.Actor,
) -> Calculation:
    """Record a calculation for the worker. Raises `CalculationRunning`: one at a time per tenant."""
    await table.lock_recommendations(connection, context.tenant_id)
    if await table.running_calculation(connection) is not None:
        raise CalculationRunning("a calculation is running; wait until it ends")
    made = await table.insert_calculation(
        connection, context.tenant_id, uuid7(), plan_version_id, run_id, edits_seq, actor.id
    )
    await audit.record(
        connection,
        context.tenant_id,
        actor,
        "replenishment_calculation.requested",
        target=(CALCULATION, made.id),
        details={"plan_version_id": str(plan_version_id), "edits_seq": edits_seq},
    )
    return made


async def get_calculation(unit_of_work: UnitOfWork, context: TenantContext, id_: UUID) -> Calculation:
    async with unit_of_work.transaction(context) as connection:
        found = await table.get_calculation(connection, id_)
    if found is None:
        raise CalculationNotFound("no such calculation")
    return _own(found)


def _own(one: Calculation) -> Calculation:
    """Without its counts for a limited caller: they are of the whole tenant."""
    return one if current_scope() is None else replace(one, proposed=None, skipped=None)


async def list_calculations(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[Calculation], str | None]:
    async with unit_of_work.transaction(context) as connection:
        found, cursor = await table.list_calculations(connection, page)
    return [_own(one) for one in found], cursor


async def list_recommendations(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    page: PageParams,
    state: State,
    item_code: str | None = None,
    location_code: str | None = None,
) -> tuple[list[Recommendation], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await table.list_recommendations(connection, page, state, item_code, location_code)


# ---- decisions --------------------------------------------------------------------------------------------- #


async def accept(
    unit_of_work: UnitOfWork, context: TenantContext, seen: Sequence[Seen], *, actor: audit.Actor
) -> list[Recommendation]:
    """All of them, or none. Raises `RecommendationNotFound` or `RecommendationChanged`."""
    async with _deciding(unit_of_work, context, seen, {State.PROPOSED}) as (connection, now, _):
        await table.change(connection, _ids(seen), state=State.ACCEPTED.value, decided_at=now, decided_by=actor.id)
        return await _decided(connection, context, seen, "recommendation.accepted", actor)


async def reject(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    seen: Sequence[Seen],
    reason: RejectionReason,
    *,
    actor: audit.Actor,
) -> list[Recommendation]:
    """As `accept`."""
    async with _deciding(unit_of_work, context, seen, {State.PROPOSED}) as (connection, now, _):
        decision = {"state": State.REJECTED.value, "reason": reason.value, "decided_at": now, "decided_by": actor.id}
        await table.change(connection, _ids(seen), **decision)
        return await _decided(connection, context, seen, "recommendation.rejected", actor, {"reason": reason.value})


async def reopen(
    unit_of_work: UnitOfWork, context: TenantContext, seen: Sequence[Seen], *, actor: audit.Actor
) -> list[Recommendation]:
    """Take back an acceptance or a rejection. One of an older calculation is then expired. As `accept`."""
    async with _deciding(unit_of_work, context, seen, {State.ACCEPTED, State.REJECTED}) as (connection, now, _):
        await table.reopen(connection, _ids(seen), now)
        return await _decided(connection, context, seen, "recommendation.reopened", actor)


async def change_quantity(
    unit_of_work: UnitOfWork, context: TenantContext, seen: Seen, quantity: float, *, actor: audit.Actor
) -> Recommendation:
    """Of one that is still proposed. As `accept`, and raises `InvalidOrderQuantity` for a quantity that
    does not keep the minimum and the lots."""
    async with _deciding(unit_of_work, context, [seen], {State.PROPOSED}) as (connection, _, found):
        one = found[seen.id]
        check_quantity(quantity, one.minimum_order_quantity, one.lot_multiple)
        if quantity == one.quantity:
            return one
        await table.change(connection, [seen.id], quantity=quantity)
        # The log keeps no value that a person entered. The row has both quantities.
        (changed,) = await _decided(connection, context, [seen], "recommendation.changed", actor)
        return changed


@asynccontextmanager
async def _deciding(
    unit_of_work: UnitOfWork, context: TenantContext, seen: Sequence[Seen], states: Collection[State]
) -> AsyncIterator[tuple[AsyncConnection, datetime, Mapping[UUID, Recommendation]]]:
    """A transaction with the lock, its time and the suggestions, each as the caller saw it and in one of `states`."""
    async with unit_of_work.transaction(context) as connection:
        now = await table.lock_recommendations(connection, context.tenant_id)
        yield connection, now, await _checked(connection, seen, states)


async def _checked(
    connection: AsyncConnection, seen: Sequence[Seen], states: Collection[State]
) -> Mapping[UUID, Recommendation]:
    """Raises `RecommendationNotFound`, `OutsideDataScope` when any is outside the caller's, or `RecommendationChanged`
    with all that are not as the caller saw them."""
    found = await table.read_some(connection, _ids(seen))
    if any(one.id not in found for one in seen):
        raise RecommendationNotFound("no such suggestion; read the list again")
    own = await table.inside(connection)
    if own and await table.count_some(connection, _ids(seen), own) != len(found):
        raise OutsideDataScope("a suggestion is outside your data scope")
    changed = {
        one.id: found[one.id]
        for one in seen
        if found[one.id].revision != one.revision or found[one.id].state not in states
    }
    if changed:
        raise RecommendationChanged("a suggestion changed or expired since you read it", changed=list(changed.values()))
    return found


async def _decided(
    connection: AsyncConnection,
    context: TenantContext,
    seen: Sequence[Seen],
    action: str,
    actor: audit.Actor,
    more: Mapping[str, str | int | None] | None = None,
) -> list[Recommendation]:
    """One event each, and the suggestions as they are now, in the caller's order."""
    found = await table.read_some(connection, _ids(seen))
    for one in seen:
        details: dict[str, str | int | None] = {
            "calculation_id": str(found[one.id].calculation_id),
            "revision": found[one.id].revision,
        }
        await audit.record(
            connection,
            context.tenant_id,
            actor,
            action,
            target=(RECOMMENDATION, one.id),
            details={**details, **(more or {})},
        )
    return [found[one.id] for one in seen]


def _ids(seen: Sequence[Seen]) -> list[UUID]:
    return list(dict.fromkeys(one.id for one in seen))


# ---- releases ---------------------------------------------------------------------------------------------- #


async def release_in(
    connection: AsyncConnection, context: TenantContext, seen: Sequence[Seen] | None, *, actor: audit.Actor
) -> tuple[Release, int]:
    """Give the accepted suggestions, or those of `seen`, to a new release, for good; and how many accepted ones are
    left. Without `seen` it is all that are inside the caller's data scope. Raises `NothingToRelease`, or as
    `accept`."""
    now = await table.lock_recommendations(connection, context.tenant_id)
    if seen is not None:
        await _checked(connection, seen, {State.ACCEPTED})
    ids, accepted = await table.accepted_ids(connection, MAX_RELEASED)
    if seen is not None:
        ids = _ids(seen)
    if not ids:
        raise NothingToRelease("no suggestion is accepted and waiting")
    made = await table.insert_release(connection, context.tenant_id, uuid7(), actor.id, len(ids))
    moved = await table.release(connection, made.id, ids, now.astimezone(UTC).date())
    if moved != len(ids):
        raise RuntimeError(f"a release took {moved} of {len(ids)} suggestions under the lock")
    await audit.record(
        connection,
        context.tenant_id,
        actor,
        "purchase_release.created",
        target=(RELEASE, made.id),
        details={"lines": len(ids)},
    )
    return made, accepted - len(ids)


async def get_release(unit_of_work: UnitOfWork, context: TenantContext, id_: UUID) -> Release:
    async with unit_of_work.transaction(context) as connection:
        found = await table.get_release(connection, id_)
    if found is None:
        raise ReleaseNotFound("no such purchase release")
    return found


async def list_releases(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[Release], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await table.list_releases(connection, page)


async def list_lines(
    unit_of_work: UnitOfWork, context: TenantContext, release_id: UUID, page: PageParams
) -> tuple[list[Recommendation], str | None]:
    await get_release(unit_of_work, context, release_id)
    async with unit_of_work.transaction(context) as connection:
        return await table.list_lines(connection, release_id, page)


# The columns of a release's file, and of its lines in the API: what an ERP needs to make the order, once.
LINE_COLUMNS: dict[str, pa.DataType] = {
    "id": pa.string(),
    "item_code": pa.string(),
    "location_code": pa.string(),
    "quantity": pa.float64(),
    "order_date": pa.date32(),
    "expected_receipt": pa.date32(),
}
_RENAMED = {"id": "suggestion_id"}
BLOCK_LINES = 10_000


async def read_release_rows(
    unit_of_work: UnitOfWork, context: TenantContext, release_id: UUID
) -> tuple[list[str], Generator[pa.Table], int]:
    """The header, the blocks and the number of rows of a release's file (`forecasting.api.ReleaseRows`). The blocks
    are for a thread other than the event loop's."""
    found = await get_release(unit_of_work, context, release_id)
    header = [_RENAMED.get(name, name) for name in LINE_COLUMNS]
    loop = asyncio.get_running_loop()

    async def read(after: table.After | None) -> list[Mapping[str, object]]:
        async with unit_of_work.transaction(context) as connection:
            return [
                dict(row)
                for row in await table.read_lines(connection, release_id, list(LINE_COLUMNS), after, BLOCK_LINES)
            ]

    def blocks() -> Generator[pa.Table]:
        after = None
        while rows := asyncio.run_coroutine_threadsafe(read(after), loop).result():
            last = rows[-1]
            after = table.After(str(last["item_code"]), str(last["location_code"]), UUID(str(last["id"])))
            columns = {
                _RENAMED.get(name, name): pa.array([_plain(row[name]) for row in rows], kind)
                for name, kind in LINE_COLUMNS.items()
            }
            yield pa.table(columns)

    return header, blocks(), found.lines


def _plain(value: object) -> object:
    return value if isinstance(value, float | str | date) else str(value)
