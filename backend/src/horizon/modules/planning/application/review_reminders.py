"""Telling the owners of a demand review of its deadline (issue #45, 05-planning-engine §2.1): the scheduler's side,
which writes an event, and whom the event tells, for the worker that delivers it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.deadlines import event_id, look
from horizon.core.outbox import write_event
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.planning.domain.demand_review import DemandReview
from horizon.modules.planning.domain.versions import PlanStatus, PlanVersion
from horizon.modules.planning.infrastructure import adjustments_table, demand_reviews_table, versions_table
from horizon.modules.tenancy import api as tenancy

REVIEW_DEADLINE_TOPIC = "planning.review_deadline"


@dataclass(frozen=True, slots=True)
class ReviewTold:
    scope: str
    user_ids: tuple[str, ...]


async def remind_of_review(
    unit_of_work: UnitOfWork, context: TenantContext, plan_version_id: str, now: datetime
) -> datetime | None:
    """The scheduler's starter: write what is to be told now, and say when to look again. None once the plan is no draft
    or the deadline has passed. It starts no workflow, since all of it is one short transaction."""
    async with unit_of_work.transaction(context) as connection:
        found = await _open_review(connection, UUID(plan_version_id))
        if found is None:
            return None
        _, review = found
        phase, next_at = look(review.due_at, now)
        if phase is not None:
            payload: dict[str, str | int] = {
                "plan_version_id": plan_version_id,
                "round": review.round,
                "due_at": review.due_at.astimezone(UTC).isoformat(),
                "phase": phase.value,
            }
            id_ = event_id(f"demand-review:{plan_version_id}", review.round, review.due_at, phase)
            await write_event(connection, context, id_, REVIEW_DEADLINE_TOPIC, payload)
        return next_at


async def review_told(
    connection: AsyncConnection, plan_version_id: UUID, round_: int, due_at: datetime
) -> ReviewTold | None:
    """The owners who have not signed the plan as it is now and may still approve. None when it went to review, or has
    another round or deadline, meanwhile."""
    found = await _open_review(connection, plan_version_id)
    if found is None or found[1].round != round_ or found[1].due_at != due_at:
        return None
    version, review = found
    waiting = [owner.user_id for owner in review.owners if owner.signed_at is None]
    can = await tenancy.who_can(connection, waiting, Permission.STAGES_APPROVE)
    return ReviewTold(version.scope, tuple(one for one in waiting if one in can))


async def _open_review(connection: AsyncConnection, plan_version_id: UUID) -> tuple[PlanVersion, DemandReview] | None:
    version = await versions_table.get_version(connection, plan_version_id)
    if version is None or version.status is not PlanStatus.DRAFT:
        return None
    seq = (await adjustments_table.progress(connection, plan_version_id)).last
    review = await demand_reviews_table.get_review(connection, plan_version_id, seq)
    return None if review is None else (version, review)
