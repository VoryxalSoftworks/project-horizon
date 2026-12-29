"""Writing and reading the audit log."""

from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.auditing import ACTION
from horizon.core.http.pagination import PageParams
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.domain.event import Actor, Detail, Event
from horizon.modules.audit.infrastructure.events_table import EventFilter, insert_event, read_events


async def record(
    connection: AsyncConnection,
    tenant_id: UUID,
    actor: Actor,
    action: str,
    *,
    target: tuple[str, UUID | str],
    details: Mapping[str, Detail] | None = None,
) -> UUID:
    """Record that `actor` did `action` (`upload.requested`) to `target`, a type and an id.

    Call it in the transaction of the change, on its connection: then the change and its event are both kept or
    neither is. Record only what changed something. `details` takes ids, versions and counts, never a value the
    tenant entered or sent. The request and trace ids are added here. Returns the event's
    id, which most callers have no use for.
    """
    if not ACTION.fullmatch(action):
        raise ValueError("an action is named like 'upload.requested'")
    target_type, target_id = target
    return await insert_event(connection, tenant_id, actor, action, target_type, str(target_id), details or {})


async def list_events(
    unit_of_work: UnitOfWork, context: TenantContext, wanted: EventFilter, page: PageParams
) -> tuple[list[Event], str | None]:
    """One page of the tenant's events, the newest first, and the next page's cursor."""
    async with unit_of_work.transaction(context) as connection:
        return await read_events(connection, wanted, page)
