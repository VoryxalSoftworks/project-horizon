"""Plan versions: made from the published forecast run, and moved along their lifecycle (issue #29,
05-planning-engine §2). Every change and its audit event are one transaction."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams
from horizon.core.http.preconditions import Precondition
from horizon.core.ids import uuid7
from horizon.core.outbox import write_event
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.catalog.api import read_latest_hierarchy_versions_in
from horizon.modules.planning.domain.errors import AdjustmentsPending, PlanVersionNotFound
from horizon.modules.planning.domain.versions import Move, PlanStatus, PlanVersion, after
from horizon.modules.planning.infrastructure import adjustments_table, versions_table

PLAN_VERSION = "plan_version"  # the audit target type
PUBLISHED_TOPIC = "planning.version_published"
_EVENTS = uuid.UUID("5d0c7a52-6f0e-4d5b-9a43-1c8f2be71330")  # namespace of the ids of planning's events
ACTIONS = {
    Move.SUBMIT: "plan_version.submitted",
    Move.REOPEN: "plan_version.reopened",
    Move.PUBLISH: "plan_version.published",
    Move.FREEZE: "plan_version.frozen",
}

# Keeps the run for as long as plans exist and returns its scope; refuses one that is not its scope's published run.
# The forecasting module has it. Its `api.py` needs the `ml` group, which the API's image does not have, so the
# entrypoint passes it in.
PinRun = Callable[[AsyncConnection, TenantContext, UUID], Awaitable[str]]


async def create_version_in(
    connection: AsyncConnection, context: TenantContext, run_id: UUID, name: str, *, pin_run: PinRun, actor: Actor
) -> PlanVersion:
    """A new draft on the run, with the latest version of each hierarchy, in the caller's transaction."""
    scope = await pin_run(connection, context, run_id)
    await versions_table.lock_scope(connection, context.tenant_id, scope)
    version_id, number = uuid7(), await versions_table.next_number(connection, scope)
    values = {
        "id": version_id,
        "scope": scope,
        "version": number,
        "name": name,
        "run_id": run_id,
        "created_by": actor.id,
    }
    await versions_table.insert_version(connection, context.tenant_id, values)
    latest = await read_latest_hierarchy_versions_in(connection)
    await versions_table.insert_hierarchies(connection, context.tenant_id, version_id, latest)
    details: dict[str, str | int | None] = {"scope": scope, "version": number, "run_id": str(run_id)}
    await record(
        connection,
        context.tenant_id,
        actor,
        "plan_version.created",
        target=(PLAN_VERSION, version_id),
        details=details,
    )
    return await _existing(connection, version_id)


async def move_version(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    version_id: UUID,
    move: Move,
    *,
    expected: Precondition,
    actor: Actor,
) -> PlanVersion:
    """Move the version the caller saw. Publishing one supersedes the scope's published version and writes its
    `planning.version_published` event. Raises PlanVersionNotFound, PlanVersionWrongState,
    AdjustmentsPending or PreconditionFailed, and then changes nothing."""
    async with unit_of_work.transaction(context) as connection:
        scope = (await _existing(connection, version_id)).scope
        await versions_table.lock_scope(connection, context.tenant_id, scope)
        version = await _existing(connection, version_id)
        expected.check(version.tag)
        to = after(move, version.status)
        if move is Move.SUBMIT:
            await versions_table.lock_version(connection, version_id)
            progress = await adjustments_table.progress(connection, version_id)
            if progress.pending:
                raise AdjustmentsPending("edits of the version are still being applied", retry_after=3)
        if to is PlanStatus.PUBLISHED:
            replaced = await versions_table.published_version(connection, scope)
            if replaced is not None:
                await versions_table.supersede_version(connection, replaced)
                await _record(connection, context, actor, "plan_version.superseded", replaced, by=version_id)
        await versions_table.move_version(connection, version, move, to, actor.id)
        await _record(connection, context, actor, ACTIONS[move], version)
        if to is PlanStatus.PUBLISHED:  # once in a version's life, so its id names the event
            payload: dict[str, str | int] = {
                "plan_version_id": str(version_id),
                "version": version.version,
                "run_id": str(version.run_id),
                "scope": scope,
            }
            event_id = uuid.uuid5(_EVENTS, f"{PUBLISHED_TOPIC}:{version_id}")
            await write_event(connection, context, event_id, PUBLISHED_TOPIC, payload)
        return await _existing(connection, version_id)


async def get_version(unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID) -> PlanVersion:
    async with unit_of_work.transaction(context) as connection:
        return await _existing(connection, version_id)


async def list_versions(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    page: PageParams,
    *,
    scope: str | None = None,
    status: PlanStatus | None = None,
) -> tuple[list[PlanVersion], str | None]:
    """One page of the tenant's versions, the newest first, and the next page's cursor."""
    async with unit_of_work.transaction(context) as connection:
        return await versions_table.read_page(connection, page, scope=scope, status=status)


async def _existing(connection: AsyncConnection, version_id: UUID) -> PlanVersion:
    found = await versions_table.get_version(connection, version_id)
    if found is None:
        raise PlanVersionNotFound("no such plan version")
    return found


async def _record(
    connection: AsyncConnection,
    context: TenantContext,
    actor: Actor,
    action: str,
    version: PlanVersion,
    *,
    by: UUID | None = None,
) -> None:
    details: dict[str, str | int | None] = {"scope": version.scope, "version": version.version}
    if by is not None:
        details["superseded_by"] = str(by)
    await record(connection, context.tenant_id, actor, action, target=(PLAN_VERSION, version.id), details=details)
