"""HTTP routes of a tenant's members and their invitations (issue #77, ADR-0023). Keep handlers thin.

- The tenant comes only from the verified access token; another tenant's member or change is not found (404).
- `users.manage` lists, invites, changes and removes members. An invitee has no role yet, so accepting needs none: the
  invitation is found by the token's own tenant and user.
- The API changes nothing in the identity provider. A change answers 202 and is made by the identity worker; its
  outcome is at `/v1/member-changes/{change_id}`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends
from fastapi.responses import JSONResponse, Response
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import no_planning_data
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import no_permission_needed, require_permission
from horizon.core.http.preconditions import IfMatch, quoted
from horizon.core.http.rate_limits import cost
from horizon.core.http.resources import Database, Workflows
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Caller
from horizon.modules.tenancy.application import member_requests as service
from horizon.modules.tenancy.domain.errors import (
    InvitationNotFound,
    MemberChangeNotFound,
    MemberExists,
    MemberHasDataScope,
    MemberNotFound,
    OwnMembership,
)
from horizon.modules.tenancy.domain.members import Member, MemberChange, normal_email
from horizon.modules.tenancy.workflows.member_change_starter import start_member_change

router = api_router(
    tags=["tenancy"], dependencies=[Depends(no_planning_data("the tenant's members, sign-in and flags"))]
)

MANAGE = Depends(require_permission(Permission.USERS_MANAGE))
ETAG = {"ETag": {"description": "The version, for If-Match (09-api-design §3.5)", "schema": {"type": "string"}}}

# The roles of the permission matrix (08 §3); a test keeps the two equal.
Role = Literal[
    "tenant-admin", "planning-admin", "demand-planner", "supply-planner", "contributor", "approver", "viewer"
]
Roles = Annotated[list[Role], Field(min_length=1, max_length=7, description="Everything the member may do (08 §3)")]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InvitationIn(_Model):
    email: Annotated[str, Field(min_length=3, max_length=254), AfterValidator(normal_email)]
    roles: Roles
    locale: Literal["pt-BR", "en"] = Field("pt-BR", description="The language of the invitation's mail")


class RolesIn(_Model):
    roles: Roles


class MemberOut(_Model):
    id: UUID
    user_id: str = Field(description="The identity provider's subject, as `GET /v1/me` names the caller")
    email: str | None
    roles: list[str] = Field(description="In order. An invited member holds them only once they accept")
    state: str = Field(description="invited, active, or disabled by an operator")
    expires_at: datetime | None = Field(description="Until when an invitation can be accepted; null for the others")
    through_provider: bool = Field(
        description="Signs in through the organization's own identity provider, as of the last daily comparison"
    )
    roles_from_provider: bool = Field(description="The provider's groups decide the roles: they cannot be changed here")

    @classmethod
    def of(cls, member: Member, *, groups_decide: bool) -> MemberOut:
        return cls(
            id=member.id,
            user_id=member.user_id,
            email=member.email,
            roles=sorted(member.roles),
            state=member.state.value,
            expires_at=member.expires_at,
            through_provider=member.federated,
            roles_from_provider=member.federated and groups_decide,
        )


class MemberChangeOut(_Model):
    id: UUID
    member_id: UUID
    kind: str = Field(description="invite, accept, roles or remove")
    status: str = Field(description="running, done or failed")
    error_code: str | None = Field(description="Why it failed")

    @classmethod
    def of(cls, change: MemberChange) -> MemberChangeOut:
        status, error_code = change.outcome(datetime.now(UTC))
        return cls(
            id=change.id,
            member_id=change.member_id,
            kind=change.kind.value,
            status=status.value,
            error_code=error_code,
        )


def _starter(workflows: Workflows) -> service.StartChange:
    async def start(context: TenantContext, change_id: UUID) -> None:
        await start_member_change(workflows, context, change_id)

    return start


Starter = Annotated[service.StartChange, Depends(_starter)]


def _accepted(change: MemberChange) -> JSONResponse:
    body = MemberChangeOut.of(change).model_dump(mode="json")
    return JSONResponse(body, status_code=202, headers={"Location": f"/v1/member-changes/{change.id}"})


@router.post(
    "/invitations",
    status_code=202,
    response_model=MemberChangeOut,
    dependencies=[MANAGE],
    openapi_extra=cost(20),  # each one sends a mail
)
@audited("invitation.requested")
@raises(MemberExists, MemberHasDataScope)
async def invite_member(
    body: InvitationIn,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
    start: Starter,
) -> Response:
    """Invite someone by e-mail, with the roles they will hold. The mail's link works for 3 days, once. Inviting the
    same address again sends a new one. The change fails with `invitation_not_possible` for an address that cannot be
    invited."""
    async with database.transaction(identity.tenant) as connection:

        async def create() -> Response:
            change = await service.request_invitation_in(
                connection,
                identity.tenant,
                email=body.email,
                roles=frozenset(body.roles),
                locale=body.locale,
                actor=actor,
            )
            return _accepted(change)

        response = await idempotent.respond(connection, create)
    if response.status_code == 202:  # after the commit: the worker finds the change. A replay starts nothing twice.
        await start(identity.tenant, UUID(json.loads(bytes(response.body))["id"]))
    return response


@router.post(
    "/invitations:accept",
    status_code=202,
    response_model=MemberChangeOut,
    dependencies=[
        Depends(no_permission_needed("an invitee holds no role until they accept, and can accept only their own")),
        Depends(not_idempotent("safe to repeat: an invitation is accepted once")),
    ],
)
@audited("invitation.accepted")
@raises(InvitationNotFound)
async def accept_invitation(identity: Identity, actor: Caller, database: Database, start: Starter) -> JSONResponse:
    """Accept the caller's invitation to the tenant they are signed in to. The roles come with the next access token
    issued after the change is done: refresh it until `GET /v1/me` shows them."""
    return _accepted(await service.accept_invitation(database, start, identity.tenant, actor=actor))


@router.get("/members", dependencies=[MANAGE])
@raises()
async def list_members(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[MemberOut]:
    """The tenant's members and the people invited, in the order they were."""
    found, cursor = await service.list_members(database, identity.tenant, page)
    decide = await service.groups_decide(database, identity.tenant, found)
    return CursorPage(items=[MemberOut.of(member, groups_decide=decide) for member in found], next_cursor=cursor)


@router.get("/members/{member_id}", responses={200: {"headers": ETAG}}, dependencies=[MANAGE])
@raises(MemberNotFound)
async def read_member(member_id: UUID, identity: Identity, database: Database, response: Response) -> MemberOut:
    member = await service.get_member(database, identity.tenant, member_id)
    response.headers["ETag"] = quoted(member.tag)
    return MemberOut.of(member, groups_decide=await service.groups_decide(database, identity.tenant, [member]))


@router.put("/members/{member_id}/roles", status_code=202, response_model=MemberChangeOut, dependencies=[MANAGE])
@audited("member.roles_requested")
@raises(MemberNotFound, OwnMembership, MemberHasDataScope)
async def change_member_roles(
    member_id: UUID,
    body: RolesIn,
    expected: IfMatch,
    identity: Identity,
    actor: Caller,
    database: Database,
    start: Starter,
) -> JSONResponse:
    """Give a member exactly these roles. Their sessions end, so they sign in again with the new ones."""
    change = await service.request_roles(
        database, start, identity.tenant, member_id, frozenset(body.roles), expected=expected, actor=actor
    )
    return _accepted(change)


@router.delete("/members/{member_id}", status_code=202, response_model=MemberChangeOut, dependencies=[MANAGE])
@audited("member.removal_requested")
@raises(MemberNotFound, OwnMembership)
async def remove_member(
    member_id: UUID, identity: Identity, actor: Caller, database: Database, start: Starter
) -> JSONResponse:
    """Remove a member, or cancel an invitation. Their sessions end; an access token already issued lasts at most 5
    minutes more."""
    return _accepted(await service.request_removal(database, start, identity.tenant, member_id, actor=actor))


@router.get("/member-changes/{change_id}", dependencies=[MANAGE])
@raises(MemberChangeNotFound)
async def read_member_change(change_id: UUID, identity: Identity, database: Database) -> MemberChangeOut:
    """How a change is going. Poll it until it is no longer `running`."""
    return MemberChangeOut.of(await service.get_member_change(database, identity.tenant, change_id))
