"""HTTP routes of a member's data scope (issue #562, 08-multi-tenancy-and-security §3): which part of the planning data
they may see and edit. A tenant admin (`users.manage`) reads, sets and removes it. Keep handlers thin."""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Response
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.data_scope import MAX_CODES, MAX_LEVEL, DataScope, Dimension, InvalidDataScope, Limit
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import no_planning_data
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.preconditions import IfMatch, quoted
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.tenancy.application import data_scopes as service
from horizon.modules.tenancy.domain.errors import MemberIsAdmin, MemberNotFound, OwnMembership

router = api_router(tags=["tenancy"])

DECLARED = [
    Depends(require_permission(Permission.USERS_MANAGE)),
    Depends(no_planning_data("which nodes a member is limited to, for a tenant admin")),
]
ETAG = {"ETag": {"description": "The version, for If-Match (09-api-design §3.5)", "schema": {"type": "string"}}}
Code = Annotated[str, Field(min_length=1, max_length=200)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ScopeLimit(_Model):
    hierarchy: Literal["product", "location", "customer", "channel"]
    level: int = Field(ge=1, le=MAX_LEVEL, description="1 for items, locations, customers or channels; nodes above it")
    codes: list[Code] = Field(min_length=1, max_length=MAX_CODES, description="Any of these nodes counts")


class DataScopeIn(_Model):
    limits: list[ScopeLimit] = Field(
        min_length=1, max_length=4, description="Each hierarchy once. What the member sees is inside all of them"
    )


class DataScopeOut(_Model):
    limits: list[ScopeLimit] = Field(description="Empty when the member sees the whole tenant")

    @classmethod
    def of(cls, scope: DataScope | None) -> DataScopeOut:
        found = () if scope is None else scope.limits
        return cls(
            limits=[ScopeLimit(hierarchy=one.hierarchy.value, level=one.level, codes=list(one.codes)) for one in found]
        )


@router.get("/members/{member_id}/data-scope", responses={200: {"headers": ETAG}}, dependencies=DECLARED)
@raises(MemberNotFound)
async def read_data_scope(member_id: UUID, identity: Identity, database: Database, response: Response) -> DataScopeOut:
    """The part of the planning data that the member may see and edit."""
    scope = await service.get_data_scope(database, identity.tenant, member_id)
    response.headers["ETag"] = quoted(service.tag_of(scope))
    return DataScopeOut.of(scope)


@router.put("/members/{member_id}/data-scope", responses={200: {"headers": ETAG}}, dependencies=DECLARED)
@audited("member.data_scope_changed")
@raises(MemberNotFound, OwnMembership, MemberIsAdmin, InvalidDataScope)
async def set_data_scope(
    member_id: UUID,
    body: DataScopeIn,
    expected: IfMatch,
    identity: Identity,
    actor: Caller,
    database: Database,
    response: Response,
) -> DataScopeOut:
    """Limit a member, also one who has not accepted yet, to nodes of the hierarchies. It counts from their next
    request. A tenant admin cannot be limited: `409 member_is_admin`."""
    limits = tuple(Limit(Dimension(one.hierarchy), one.level, tuple(one.codes)) for one in body.limits)
    scope = await service.set_data_scope(database, identity.tenant, member_id, limits, expected=expected, actor=actor)
    response.headers["ETag"] = quoted(service.tag_of(scope))
    return DataScopeOut.of(scope)


@router.delete("/members/{member_id}/data-scope", status_code=204, dependencies=DECLARED)
@audited("member.data_scope_removed")
@raises(MemberNotFound, OwnMembership)
async def remove_data_scope(
    member_id: UUID, expected: IfMatch, identity: Identity, actor: Caller, database: Database
) -> None:
    """Let the member see the whole tenant again. Nothing changes for one who already does."""
    await service.remove_data_scope(database, identity.tenant, member_id, expected=expected, actor=actor)
