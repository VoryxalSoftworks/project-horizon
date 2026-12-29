"""The demand review of a plan version (issue #110, 05-planning-engine §2.1): its owners and deadline, and the
sign-offs, the last of which sends the plan to review. Every change and its audit events are one transaction."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.errors import Forbidden
from horizon.core.http.preconditions import Precondition
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.planning.application.versions import (
    PLAN_VERSION,
    applied_progress,
    make_move,
    version_to_move,
)
from horizon.modules.planning.domain.demand_review import DemandReview, check_deadline, check_owners
from horizon.modules.planning.domain.errors import (
    DemandReviewNotFound,
    DemandReviewStale,
    PlanVersionNotFound,
    PlanVersionWrongState,
    UnknownReviewOwner,
)
from horizon.modules.planning.domain.versions import Move, PlanStatus, PlanVersion
from horizon.modules.planning.infrastructure import adjustments_table, demand_reviews_table, versions_table
from horizon.modules.planning.infrastructure.review_due import put_review_reminder
from horizon.modules.tenancy import api as tenancy


@dataclass(frozen=True, slots=True)
class Reviewed:
    """A plan version with its demand review, and the members among the people it names."""

    version: PlanVersion
    review: DemandReview
    people: dict[str, tenancy.Member]


async def set_review(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    version_id: UUID,
    user_ids: Sequence[str],
    due_at: datetime,
    *,
    actor: Actor,
) -> Reviewed:
    """Give a draft its owners and deadline, or others. With other owners everybody signs again: who sets them cannot
    end a review by taking out whoever had not signed. The same ones again change nothing. Raises InvalidDemandReview,
    UnknownReviewOwner, PlanVersionNotFound or PlanVersionWrongState."""
    owners = check_owners(user_ids)
    async with unit_of_work.transaction(context) as connection:
        await versions_table.lock_version(connection, version_id)
        version = await _version(connection, version_id)
        if version.status is not PlanStatus.DRAFT:
            raise PlanVersionWrongState(f"the version is {version.status.value}: only a draft gets a demand review")
        review = await _review(connection, version_id)
        others = review is None or set(owners) != {owner.user_id for owner in review.owners}
        if others:  # the same ones stay, also when one may approve no more: then only the deadline can change
            colleagues = await tenancy.read_colleagues(connection, owners)
            if not all(one in colleagues and tenancy.can(colleagues[one], Permission.STAGES_APPROVE) for one in owners):
                raise UnknownReviewOwner("somebody named is no active member of the tenant who may approve stages")
        if review is None or due_at != review.due_at:  # one that passed stays while only the owners change
            check_deadline(due_at, datetime.now(UTC))
        if review is None:
            await demand_reviews_table.add_review(connection, context.tenant_id, version_id, due_at, owners, actor.id)
        elif others or due_at != review.due_at:
            await demand_reviews_table.change_review(connection, context.tenant_id, review, due_at, owners, actor.id)
        else:
            return await _reviewed(connection, version, review)
        now = await _existing(connection, version_id)
        await put_review_reminder(connection, context.tenant_id, version_id, now.due_at)
        more: dict[str, int | str] = {"owners": len(owners), "due_at": now.due_at.astimezone(UTC).isoformat()}
        await _record(connection, context, actor, "demand_review.set", version, now, more)
        return await _reviewed(connection, version, now)


async def get_review(unit_of_work: UnitOfWork, context: TenantContext, version_id: UUID) -> Reviewed:
    """Raises PlanVersionNotFound or DemandReviewNotFound."""
    async with unit_of_work.transaction(context) as connection:
        version = await _version(connection, version_id)
        return await _reviewed(connection, version, await _existing(connection, version_id))


async def sign_off(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    version_id: UUID,
    seq: int,
    *,
    expected: Precondition,
    actor: Actor,
) -> Reviewed:
    """Sign off the numbers that the plan has after the event `seq` of its log. The last owner to do it sends the plan
    to review. An owner who signs the same again changes nothing. Raises PlanVersionNotFound, DemandReviewNotFound,
    PreconditionFailed, PlanVersionWrongState, Forbidden for who is no owner, AdjustmentsPending, or DemandReviewStale
    when the plan was edited after `seq`."""
    async with unit_of_work.transaction(context) as connection:
        version = await version_to_move(connection, context, version_id, Move.SUBMIT, expected)
        review = await _existing(connection, version_id)
        owner = review.owner(actor.id)
        if owner is None:
            raise Forbidden("only an owner of the demand review signs it off")
        await applied_progress(connection, version_id)
        if seq != review.seq:
            raise DemandReviewStale(f"the plan's newest edit is {review.seq}, not {seq}: read it again")
        if owner.signed_at is None:
            await demand_reviews_table.add_sign_off(connection, context.tenant_id, review, actor.id)
            await _record(connection, context, actor, "demand_review.signed_off", version, review, {"seq": seq})
            review = await _existing(connection, version_id)
        if review.complete:
            version = await make_move(connection, context, version, Move.SUBMIT, actor=actor)
        return await _reviewed(connection, version, review)


async def _version(connection: AsyncConnection, version_id: UUID) -> PlanVersion:
    version = await versions_table.get_version(connection, version_id)
    if version is None:
        raise PlanVersionNotFound("no such plan version")
    return version


async def _review(connection: AsyncConnection, version_id: UUID) -> DemandReview | None:
    seq = (await adjustments_table.progress(connection, version_id)).last
    return await demand_reviews_table.get_review(connection, version_id, seq)


async def _existing(connection: AsyncConnection, version_id: UUID) -> DemandReview:
    review = await _review(connection, version_id)
    if review is None:
        raise DemandReviewNotFound("the plan version has no demand review")
    return review


async def _reviewed(connection: AsyncConnection, version: PlanVersion, review: DemandReview) -> Reviewed:
    named = {review.set_by, *(owner.user_id for owner in review.owners)}
    return Reviewed(version, review, await tenancy.read_colleagues(connection, named))


async def _record(
    connection: AsyncConnection,
    context: TenantContext,
    actor: Actor,
    action: str,
    version: PlanVersion,
    review: DemandReview,
    more: Mapping[str, int | str],
) -> None:
    """The plan version is the target. Who the owners of a round are is in its rows, which never change."""
    details: dict[str, str | int | None] = {"scope": version.scope, "version": version.version, "round": review.round}
    target = (PLAN_VERSION, version.id)
    await record(connection, context.tenant_id, actor, action, target=target, details={**details, **more})
