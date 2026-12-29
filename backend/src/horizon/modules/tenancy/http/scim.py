"""SCIM 2.0 for a tenant's own directory: Entra ID, Okta and what works like them (RFC 7643, 7644; issue #134,
ADR-0033). Keep handlers thin.

- `scim.provision` for all of them, which only an API key made for it holds. The tenant is the key's.
- Requests and answers have SCIM's shapes, errors included (`horizon.core.http.scim`), so a body is read here and not
  by FastAPI. Attributes may be asked for or left out on every route that answers a user.
- Groups, `/Bulk`, `/Me` and `/.search` answer `501` (`horizon.core.http.scim.is_unsupported`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, Query, Request, Response

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import RequestTooLarge
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.http.scim import PREFIX, SCIM_JSON, ScimResponse
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.tenancy.application import scim_requests as service
from horizon.modules.tenancy.domain.errors import ScimBusy, ScimInvalid, ScimUserExists, ScimUserNotFound
from horizon.modules.tenancy.domain.scim import LIST, MAX_PAGE, Draft, Person, ScimUser, names_of, shown
from horizon.modules.tenancy.domain.scim_filter import CORE, parse_filter
from horizon.modules.tenancy.domain.scim_patch import patched

router = api_router(
    tags=["scim"],
    dependencies=[Depends(require_permission(Permission.SCIM_PROVISION))],
    default_response_class=ScimResponse,
)
_ROUTES = PREFIX.removeprefix("/v1")
_BODY: dict[str, Any] = {
    "requestBody": {"required": True, "content": {SCIM_JSON: {"schema": {"type": "object"}}}},
}
MAX_BODY = 64 * 1024  # bytes: one person, with whatever a directory adds. Reading more would hold up the process
_NUMBER = re.compile(r"[+-]?[0-9]{1,9}")


def _text(description: str, name: str) -> Any:  # noqa: ANN401 - FastAPI's own type
    return Query(alias=name, description=description)


def _base(request: Request) -> str:
    return f"{str(request.base_url).rstrip('/')}{PREFIX}"


def _answer(request: Request, user: ScimUser, status: int = 200) -> ScimResponse:
    body = _shown(request, user)
    headers = {"Location": f"{_base(request)}/Users/{user.id}"} if status == 201 else None
    return ScimResponse(body, status_code=status, headers=headers)


def _shown(request: Request, user: ScimUser) -> dict[str, Any]:
    only, without = _selection(request)
    return shown(user, _base(request), only=only, without=without)


def _selection(request: Request) -> tuple[frozenset[str], frozenset[str]]:
    """The attributes that the client asks for, and those it leaves out."""
    only = names_of(request.query_params.get("attributes"))
    without = names_of(request.query_params.get("excludedAttributes"))
    if only and without:
        raise ScimInvalid("`attributes` and `excludedAttributes` do not go together")
    return only, without


async def _body(request: Request) -> Mapping[str, Any]:
    _selection(request)  # refused before anything is written
    sent = await request.body()
    if len(sent) > MAX_BODY:
        raise RequestTooLarge(f"a request body is at most {MAX_BODY} bytes")
    try:
        body = json.loads(sent)
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        raise ScimInvalid("the body is a JSON object", "invalidSyntax")
    return body


def _id(user_id: str) -> UUID:
    try:
        return UUID(user_id)
    except ValueError:
        raise ScimUserNotFound("no such user") from None


def _number(value: str | None, name: str, otherwise: int) -> int:
    if value is None:
        return otherwise
    if _NUMBER.fullmatch(value) is None:
        raise ScimInvalid(f"`{name}` is a whole number")
    return int(value)


def _list(found: list[dict[str, Any]], total: int, start: int = 1) -> ScimResponse:
    counts = {"totalResults": total, "startIndex": start, "itemsPerPage": len(found)}
    return ScimResponse({"schemas": [LIST], **counts, "Resources": found})


@router.get(f"{_ROUTES}/Users", response_model=None)
@raises(ScimInvalid)
async def find_provisioned_users(
    request: Request,
    identity: Identity,
    database: Database,
    wanted: Annotated[
        str | None, _text('Such as `userName eq "ana@example.com"`: `eq`, joined by `and`', "filter")
    ] = None,
    start: Annotated[str | None, _text("The first to answer, from 1", "startIndex")] = None,
    count: Annotated[str | None, _text(f"How many at most; never more than {MAX_PAGE}", "count")] = None,
) -> ScimResponse:
    """The people that the company's directory provisioned, in the order they came."""
    conditions = () if wanted is None else parse_filter(wanted)
    first = max(1, _number(start, "startIndex", 1))
    limit = min(MAX_PAGE, max(0, _number(count, "count", MAX_PAGE)))
    found, total = await service.find_people(database, identity.tenant, conditions, skip=first - 1, limit=limit)
    return _list([_shown(request, user) for user in found], total, first)


@router.post(
    f"{_ROUTES}/Users",
    status_code=201,
    response_model=None,
    openapi_extra=_BODY,
    dependencies=[Depends(not_idempotent("a repeat is refused as a `userName` that exists, as SCIM has it"))],
)
@audited("scim.user_created")
@raises(ScimInvalid, ScimUserExists, ScimBusy)
async def provision_user(request: Request, identity: Identity, actor: Caller, database: Database) -> ScimResponse:
    """Add a person, whose address must be in a domain that the company proved. Their account is made when they first
    sign in through the company's provider. A `password` is dropped."""
    draft = Draft()
    draft.put_all(await _body(request))
    user = await service.create_person(database, identity.tenant, draft.done(), actor=actor)
    return _answer(request, user, 201)


@router.get(f"{_ROUTES}/Users/{{user_id}}", response_model=None)
@raises(ScimUserNotFound, ScimInvalid)
async def read_provisioned_user(user_id: str, request: Request, identity: Identity, database: Database) -> ScimResponse:
    return _answer(request, await service.read_person(database, identity.tenant, _id(user_id)))


@router.put(f"{_ROUTES}/Users/{{user_id}}", response_model=None, openapi_extra=_BODY)
@audited("scim.user_changed")
@raises(ScimUserNotFound, ScimInvalid, ScimUserExists, ScimBusy)
async def replace_provisioned_user(
    user_id: str, request: Request, identity: Identity, actor: Caller, database: Database
) -> ScimResponse:
    """Replace what is kept of a person. What is left out is cleared, but for `active`, which stays: nobody loses or
    gets access by an omission."""
    body = await _body(request)

    def replaced(person: Person) -> Person:
        draft = Draft(Person("", active=person.active))
        draft.put_all(body)
        return draft.done()

    user = await service.change_person(database, identity.tenant, _id(user_id), replaced, actor=actor)
    return _answer(request, user)


@router.patch(f"{_ROUTES}/Users/{{user_id}}", response_model=None, openapi_extra=_BODY)
@audited("scim.user_changed")
@raises(ScimUserNotFound, ScimInvalid, ScimUserExists, ScimBusy)
async def change_provisioned_user(
    user_id: str, request: Request, identity: Identity, actor: Caller, database: Database
) -> ScimResponse:
    """Change some attributes: all the operations, or none. `active: false` ends the person's sessions and sign-ins
    within a minute or so; an access token already issued lasts at most 5 minutes more. `active: true` lets back in
    only somebody whom SCIM shut out."""
    body = await _body(request)
    user = await service.change_person(
        database, identity.tenant, _id(user_id), lambda person: patched(person, body), actor=actor
    )
    return _answer(request, user)


@router.delete(f"{_ROUTES}/Users/{{user_id}}", status_code=204, response_class=Response)
@audited("scim.user_deleted")
@raises(ScimUserNotFound, ScimBusy)
async def delete_provisioned_user(user_id: str, identity: Identity, actor: Caller, database: Database) -> Response:
    """Forget a person and end their access, as `active: false` does. What they did in Horizon keeps their id."""
    await service.delete_person(database, identity.tenant, _id(user_id), actor=actor)
    return Response(status_code=204)


# ---- what there is ----------------------------------------------------------------------------------------------- #

_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Schema"
_TYPE = "urn:ietf:params:scim:schemas:core:2.0:ResourceType"
_CONFIG = "urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"


def _attribute(
    name: str, kind: str = "string", *, parts: tuple[dict[str, Any], ...] = (), **more: Any
) -> dict[str, Any]:  # noqa: ANN401
    found: dict[str, Any] = {"name": name, "type": kind, "multiValued": False, "required": False, "caseExact": False}
    found |= {"mutability": "readWrite", "returned": "default", "uniqueness": "none", **more}
    return found | ({"subAttributes": list(parts)} if parts else {})


def _user_schema(base: str) -> dict[str, Any]:
    address = (_attribute("value"), _attribute("type", canonicalValues=["work"]), _attribute("primary", "boolean"))
    return {
        "schemas": [_SCHEMA],
        "id": CORE,
        "name": "User",
        "description": "What Horizon keeps of a user. The other attributes of SCIM are taken and dropped.",
        "attributes": [
            _attribute("userName", required=True, uniqueness="server"),
            _attribute("externalId", caseExact=True),
            _attribute("name", "complex", parts=(_attribute("givenName"), _attribute("familyName"))),
            _attribute("displayName"),
            _attribute("emails", "complex", multiValued=True, parts=address),
            _attribute("active", "boolean"),
        ],
        "meta": {"resourceType": "Schema", "location": f"{base}/Schemas/{CORE}"},
    }


def _user_type(base: str) -> dict[str, Any]:
    return {
        "schemas": [_TYPE],
        "id": "User",
        "name": "User",
        "endpoint": "/Users",
        "schema": CORE,
        "meta": {"resourceType": "ResourceType", "location": f"{base}/ResourceTypes/User"},
    }


@router.get(f"{_ROUTES}/ServiceProviderConfig", response_model=None)
@raises()
async def read_scim_configuration(request: Request) -> ScimResponse:
    """Which parts of SCIM there are."""
    no = {"supported": False}
    scheme = {
        "type": "oauthbearertoken",
        "name": "API key",
        "description": "An API key of Horizon with the permission scim.provision, as a bearer token",
        "primary": True,
    }
    return ScimResponse(
        {
            "schemas": [_CONFIG],
            "patch": {"supported": True},
            "bulk": {**no, "maxOperations": 0, "maxPayloadSize": 0},
            "filter": {"supported": True, "maxResults": MAX_PAGE},
            "changePassword": no,
            "sort": no,
            "etag": no,
            "authenticationSchemes": [scheme],
            "meta": {"resourceType": "ServiceProviderConfig", "location": f"{_base(request)}/ServiceProviderConfig"},
        }
    )


@router.get(f"{_ROUTES}/ResourceTypes", response_model=None)
@raises()
async def list_scim_resource_types(request: Request) -> ScimResponse:
    return _list([_user_type(_base(request))], 1)


@router.get(f"{_ROUTES}/ResourceTypes/User", response_model=None)
@raises()
async def read_scim_resource_type(request: Request) -> ScimResponse:
    return ScimResponse(_user_type(_base(request)))


@router.get(f"{_ROUTES}/Schemas", response_model=None)
@raises()
async def list_scim_schemas(request: Request) -> ScimResponse:
    return _list([_user_schema(_base(request))], 1)


@router.get(f"{_ROUTES}/Schemas/{CORE}", response_model=None)
@raises()
async def read_scim_schema(request: Request) -> ScimResponse:
    return ScimResponse(_user_schema(_base(request)))
