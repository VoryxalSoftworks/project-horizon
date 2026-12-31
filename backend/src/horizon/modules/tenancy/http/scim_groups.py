"""The groups of a tenant's own directory over SCIM 2.0 (RFC 7643 §4.2, 7644; issue #591, ADR-0035). Keep handlers thin.

As for users (`scim`): `scim.provision` for all of them, the tenant is the key's, and bodies are read here. A request
can name every member of a group, so bodies may be larger (`horizon.core.http.scim.body_limit_of`)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, Request, Response
from fastapi.concurrency import run_in_threadpool

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.http.scim import MAX_GROUP_BODY, SCIM_JSON, ScimResponse
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.tenancy.application import scim_group_requests as service
from horizon.modules.tenancy.domain.errors import ScimBusy, ScimGroupExists, ScimGroupNotFound, ScimInvalid
from horizon.modules.tenancy.domain.scim import MAX_PAGE, is_wanted
from horizon.modules.tenancy.domain.scim_filter import parse_filter
from horizon.modules.tenancy.domain.scim_groups import Edit, ScimGroup, created, patched, replaced, shown_group
from horizon.modules.tenancy.http.scim import (
    BODY,
    ROUTES,
    base_of,
    body_of,
    described,
    listed,
    number,
    selection,
)

router = api_router(
    tags=["scim"],
    dependencies=[Depends(require_permission(Permission.SCIM_PROVISION))],
    default_response_class=ScimResponse,
)
_GROUPS = f"{ROUTES}/Groups"
_GROUP = f"{_GROUPS}/{{group_id}}"


def _answer(request: Request, group: ScimGroup, status: int = 200) -> ScimResponse:
    only, without = selection(request)
    base = base_of(request)
    headers = {"Location": f"{base}/Groups/{group.id}"} if status == 201 else None
    return ScimResponse(shown_group(group, base, only=only, without=without), status_code=status, headers=headers)


async def _edit(request: Request, read: Callable[[Mapping[str, Any]], Edit]) -> Edit:
    """What the body asks for. It can have 10,000 operations: not on the event loop."""
    return await run_in_threadpool(read, await body_of(request, at_most=MAX_GROUP_BODY))


def _id(group_id: str) -> UUID:
    try:
        return UUID(group_id)
    except ValueError:
        raise ScimGroupNotFound("no such group") from None


@router.get(_GROUPS, response_model=None)
@raises(ScimInvalid)
async def find_provisioned_groups(
    request: Request,
    identity: Identity,
    database: Database,
    wanted: Annotated[
        str | None, described('Such as `displayName eq "Planners"`: `eq`, joined by `and`', "filter")
    ] = None,
    start: Annotated[str | None, described("The first to answer, from 1", "startIndex")] = None,
    count: Annotated[str | None, described(f"How many at most; never more than {MAX_PAGE}", "count")] = None,
) -> ScimResponse:
    """The groups that the company's directory sent, in the order they came. Their members are left out unless
    `attributes` asks for `members`."""
    only, without = selection(request)
    conditions = () if wanted is None else parse_filter(wanted)
    first = max(1, number(start, "startIndex", 1))
    limit = min(MAX_PAGE, max(0, number(count, "count", MAX_PAGE)))
    members = bool(only) and is_wanted("members", only, without)
    found, total = await service.find_groups(
        database, identity.tenant, conditions, skip=first - 1, limit=limit, members=members
    )
    base = base_of(request)
    return listed([shown_group(each, base, only=only, without=without) for each in found], total, first)


@router.post(
    _GROUPS,
    status_code=201,
    response_model=None,
    openapi_extra=BODY,
    dependencies=[Depends(not_idempotent("a repeat is refused as a group that exists, as SCIM has it"))],
)
@audited("scim.group_created")
@raises(ScimInvalid, ScimGroupExists, ScimBusy)
async def provision_group(request: Request, identity: Identity, actor: Caller, database: Database) -> ScimResponse:
    """Add a group, with or without members, who must be users provisioned here. It gives nobody a role: the pairs of
    group and role of the SSO connection do, at a sign-in."""
    edit = await _edit(request, created)
    return _answer(request, await service.create_group(database, identity.tenant, edit, actor=actor), 201)


@router.get(_GROUP, response_model=None)
@raises(ScimGroupNotFound, ScimInvalid)
async def read_provisioned_group(
    group_id: str, request: Request, identity: Identity, database: Database
) -> ScimResponse:
    """The group with all its members, by their ids, unless `excludedAttributes` leaves them out."""
    members = is_wanted("members", *selection(request))
    return _answer(request, await service.read_group(database, identity.tenant, _id(group_id), members=members))


@router.put(_GROUP, response_model=None, openapi_extra=BODY)
@audited("scim.group_changed")
@raises(ScimGroupNotFound, ScimInvalid, ScimGroupExists, ScimBusy)
async def replace_provisioned_group(
    group_id: str, request: Request, identity: Identity, actor: Caller, database: Database
) -> ScimResponse:
    """Replace the group. What is left out stays, its members too: nobody loses a role by an omission. An empty list of
    members removes them all."""
    edit = await _edit(request, replaced)
    group = await service.change_group(database, identity.tenant, _id(group_id), edit, actor=actor, read=True)
    return _answer(request, group)


@router.patch(
    _GROUP,
    status_code=204,
    response_class=Response,
    openapi_extra=BODY,
    responses={200: {"description": "The group, when `attributes` asks for some", "content": {SCIM_JSON: {}}}},
)
@audited("scim.group_changed")
@raises(ScimGroupNotFound, ScimInvalid, ScimGroupExists, ScimBusy)
async def change_provisioned_group(
    group_id: str, request: Request, identity: Identity, actor: Caller, database: Database
) -> Response:
    """Rename the group, and add, remove or replace members: all the operations, or none. Whoever left every group of a
    role loses the role and is signed out within a minute or so; whoever joined one is signed out, and gets the role at
    the next sign-in."""
    edit = await _edit(request, patched)
    only, without = selection(request)
    read = bool(only) and is_wanted("members", only, without)
    group = await service.change_group(database, identity.tenant, _id(group_id), edit, actor=actor, read=read)
    return _answer(request, group) if only else Response(status_code=204)


@router.delete(_GROUP, status_code=204, response_class=Response)
@audited("scim.group_deleted")
@raises(ScimGroupNotFound, ScimBusy)
async def delete_provisioned_group(group_id: str, identity: Identity, actor: Caller, database: Database) -> Response:
    """Delete the group: all its members have left it."""
    await service.delete_group(database, identity.tenant, _id(group_id), actor=actor)
    return Response(status_code=204)
