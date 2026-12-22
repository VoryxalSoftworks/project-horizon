"""HTTP routes of the identity module: the roles of a tenant's members (08 §3).

The tenant comes from the verified access token only. A user outside it is not found, whatever their id.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from pydantic import BaseModel, Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import IdentityUnavailable
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission, Role
from horizon.modules.audit.api import Caller
from horizon.modules.identity.application.members import ROLES_CHANGED, RoleDirectory, change_roles
from horizon.modules.identity.domain.errors import MemberNotFound, RolesShared

router = api_router(tags=["identity"])


@raises(IdentityUnavailable)
def _directory(request: Request) -> RoleDirectory:
    found: RoleDirectory | None = getattr(request.app.state, "role_directory", None)
    if found is None:
        raise IdentityUnavailable("members cannot be changed here: the identity provider's admin API is not configured")
    return found


Directory = Annotated[RoleDirectory, Depends(_directory)]


class MemberRolesIn(BaseModel):
    roles: set[Role] = Field(description="Every role the member will hold; the ones not named are taken away")


class MemberRolesOut(BaseModel):
    user_id: UUID
    roles: list[Role] = Field(description="The member's roles, sorted")


@router.put("/members/{user_id}/roles", dependencies=[Depends(require_permission(Permission.USERS_MANAGE))])
@audited(ROLES_CHANGED)
@raises(MemberNotFound, RolesShared)
async def set_member_roles(
    user_id: UUID, body: MemberRolesIn, identity: Identity, actor: Caller, database: Database, directory: Directory
) -> MemberRolesOut:
    """Give a member of the tenant exactly these roles. Asking for the roles they already hold changes nothing.
    Refused (409 `roles_shared`) for a user of several organizations, whose roles would change in each."""
    roles = await change_roles(database, directory, identity.tenant, user_id, frozenset(body.roles), actor=actor)
    return MemberRolesOut(user_id=user_id, roles=sorted(roles))
