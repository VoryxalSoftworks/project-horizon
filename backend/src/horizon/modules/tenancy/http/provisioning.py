"""The people that a company's directory provisions, as its tenant admins see them (issue #592). The directory itself
uses SCIM (`http/scim.py`)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.tenancy.application import provisioning as service
from horizon.modules.tenancy.domain.scim import MAX_PEOPLE, WithAccess

router = api_router(tags=["tenancy"])
MANAGE = Depends(require_permission(Permission.USERS_MANAGE))


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProvisionedPeopleOut(_Model):
    provisioned: int = Field(description=f"Whom the directory lists: at most {MAX_PEOPLE}")
    active: int
    inactive: int
    with_access: int = Field(
        description="Who still has access, inactive or deleted at the directory: `GET /v1/provisioning/people/"
        "with-access` lists them"
    )


class PersonWithAccessOut(_Model):
    id: UUID
    email: str | None = Field(description="Of the account, for somebody deleted at the directory; null once it is gone")
    name: str | None = Field(description="As the directory sent it; null when it sent none, or deleted the person")
    deleted: bool = Field(description="Deleted at the directory, and not only inactive there")
    asked_at: datetime = Field(description="When the directory asked for the end of their access")
    reason: str = Field(
        description="`last_tenant_admin`: the last tenant admin with a Horizon account. `managed_member`: a member of "
        "another organization too. `waiting`: not made yet, which normally takes less than a minute"
    )

    @classmethod
    def of(cls, person: WithAccess) -> PersonWithAccessOut:
        return cls(
            id=person.id,
            email=person.email,
            name=person.name,
            deleted=person.deleted,
            asked_at=person.asked_at,
            reason=person.reason,
        )


@router.get("/provisioning/people", dependencies=[MANAGE])
@raises()
async def count_provisioned_people(identity: Identity, database: Database) -> ProvisionedPeopleOut:
    """How many people the company's directory provisions, and how many of those it shut out still have access."""
    counts = await service.count_people(database, identity.tenant)
    return ProvisionedPeopleOut(
        provisioned=counts.active + counts.inactive,
        active=counts.active,
        inactive=counts.inactive,
        with_access=counts.with_access,
    )


@router.get("/provisioning/people/with-access", dependencies=[MANAGE])
@raises()
async def list_people_with_access(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[PersonWithAccessOut]:
    """Who is inactive or deleted at the company's directory and still has access, with the reason. It cannot show
    somebody whose address there is not the one they sign in with: no account is found for them."""
    found, cursor = await service.list_with_access(database, identity.tenant, page)
    return CursorPage(items=[PersonWithAccessOut.of(each) for each in found], next_cursor=cursor)
