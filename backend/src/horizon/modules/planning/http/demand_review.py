"""The routes of a plan version's demand review (issue #110, 05-planning-engine §2.1, 09-api-design §4). Keep handlers
thin.

A planner (`consensus.edit`) names the owners and the deadline. An owner, who may approve stages (`stages.approve`),
signs off. Any role reads. The answers have the addresses of members, so an API key gets none."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends
from fastapi.responses import Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import whole_tenant
from horizon.core.http.errors import Forbidden, WorkflowsUnavailable
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.preconditions import IfMatch, quoted
from horizon.core.http.resources import Database, WorkflowsIfAny
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.planning.application import demand_review as service
from horizon.modules.planning.application.edits import last_edit
from horizon.modules.planning.domain.demand_review import MAX_OWNERS, Owner
from horizon.modules.planning.domain.errors import (
    AdjustmentsPending,
    DemandReviewNotFound,
    DemandReviewStale,
    InvalidDemandReview,
    PlanVersionNotFound,
    PlanVersionWrongState,
    UnknownReviewOwner,
)
from horizon.modules.planning.http.comments import PersonOut
from horizon.modules.planning.http.live import TELL
from horizon.modules.planning.workflows.grid_load_starter import start_edits
from horizon.modules.tenancy import api as tenancy


@raises(Forbidden)
async def _person(identity: Identity) -> None:
    """An API key gets `403 forbidden`: the owners are people, named with their addresses."""
    if identity.is_key:
        raise Forbidden("an API key does not read demand reviews")


router = api_router(tags=["planning"])

_TAG = {"ETag": {"description": "The plan version's revision, for If-Match", "schema": {"type": "string"}}}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DemandReviewIn(_Model):
    owners: list[Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[^\x00]*$")]] = Field(
        min_length=1,
        max_length=MAX_OWNERS,
        description="The user ids of those who sign the plan off, all of them: active members who may approve stages",
    )
    due_at: AwareDatetime = Field(description="The deadline, with its time zone: in the future, within a year")


class SignOffIn(_Model):
    seq: int = Field(ge=0, le=2**31 - 1, description="The `seq` of the numbers that the owner saw")


class ReviewOwnerOut(PersonOut):
    signed_at: datetime | None = Field(description="When they signed off the plan as it is now; null until they do")

    @classmethod
    def signed(cls, owner: Owner, people: Mapping[str, tenancy.Member]) -> ReviewOwnerOut:
        return cls(**PersonOut.of(owner.user_id, people).model_dump(), signed_at=owner.signed_at)


class DemandReviewOut(_Model):
    plan_version_id: UUID
    plan_status: str = Field(description="The plan version's `status`: in_review once every owner has signed off")
    due_at: datetime
    overdue: bool = Field(description="Whether the deadline has passed and the plan is still a draft")
    round: int = Field(description="Grows when the owners change or the plan goes back to draft: all sign again")
    seq: int = Field(description="The plan's newest edit, 0 without any: what a sign-off names")
    owners: list[ReviewOwnerOut]
    set_by: PersonOut = Field(description="Who set the owners or the deadline last")
    set_at: datetime

    @classmethod
    def of(cls, found: service.Reviewed) -> DemandReviewOut:
        version, review = found.version, found.review
        return cls(
            plan_version_id=version.id,
            plan_status=version.status.value,
            due_at=review.due_at,
            overdue=review.overdue(version.status, datetime.now(UTC)),
            round=review.round,
            seq=review.seq,
            owners=[ReviewOwnerOut.signed(owner, found.people) for owner in review.owners],
            set_by=PersonOut.of(review.set_by, found.people),
            set_at=review.set_at,
        )


@router.put(
    "/plan-versions/{plan_version_id}/demand-review",
    responses={200: {"headers": _TAG}},
    dependencies=[Depends(require_permission(Permission.CONSENSUS_EDIT)), TELL, Depends(whole_tenant)],
)
@audited("demand_review.set")
@raises(PlanVersionNotFound, PlanVersionWrongState, InvalidDemandReview, UnknownReviewOwner)
async def set_demand_review(
    plan_version_id: UUID,
    body: DemandReviewIn,
    identity: Identity,
    actor: Caller,
    database: Database,
    response: Response,
) -> DemandReviewOut:
    """Give a draft a demand review, or change its owners and deadline. The plan then goes to review when every owner
    has signed it off, and no other way. Other owners start a new round: everybody signs again. Another deadline alone
    keeps the sign-offs."""
    found = await service.set_review(database, identity.tenant, plan_version_id, body.owners, body.due_at, actor=actor)
    return _answer(found, response)


@router.get(
    "/plan-versions/{plan_version_id}/demand-review",
    responses={200: {"headers": _TAG}},
    dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(_person), Depends(whole_tenant)],
)
@raises(PlanVersionNotFound, DemandReviewNotFound)
async def read_demand_review(
    plan_version_id: UUID, identity: Identity, database: Database, response: Response
) -> DemandReviewOut:
    return _answer(await service.get_review(database, identity.tenant, plan_version_id), response)


@router.post(
    "/plan-versions/{plan_version_id}/demand-review:sign-off",
    responses={200: {"headers": _TAG}},
    dependencies=[
        Depends(require_permission(Permission.STAGES_APPROVE)),
        TELL,
        Depends(
            not_idempotent("an owner has one sign-off of a plan as it is: a repeated one changes nothing or is refused")
        ),
        Depends(whole_tenant),
    ],
)
@audited("demand_review.signed_off", "plan_version.submitted")
@raises(
    PlanVersionNotFound,
    DemandReviewNotFound,
    PlanVersionWrongState,
    Forbidden,
    AdjustmentsPending,
    DemandReviewStale,
    WorkflowsUnavailable,
)
async def sign_off_demand_review(
    plan_version_id: UUID,
    body: SignOffIn,
    expected: IfMatch,
    identity: Identity,
    actor: Caller,
    database: Database,
    workflows: WorkflowsIfAny,
    response: Response,
) -> DemandReviewOut:
    """Sign off the plan as one of its owners, with the numbers it has after its edit `seq`. The last owner to sign
    sends it to review. An edit after `seq` makes it `409 demand_review_stale`, and makes the sign-offs before it count
    no more. `409 adjustments_pending` while edits are being applied."""
    try:
        found = await service.sign_off(
            database, identity.tenant, plan_version_id, body.seq, expected=expected, actor=actor
        )
    except AdjustmentsPending:  # their workflow may have been lost
        last = await last_edit(database, identity.tenant, plan_version_id)
        await start_edits(workflows, identity.tenant, plan_version_id, last)
        raise
    return _answer(found, response)


def _answer(found: service.Reviewed, response: Response) -> DemandReviewOut:
    response.headers["ETag"] = quoted(found.version.tag)
    return DemandReviewOut.of(found)
