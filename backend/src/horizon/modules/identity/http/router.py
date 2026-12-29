"""HTTP routes of the identity module. Keep handlers thin.

`GET /v1/me`: who is signed in, in which tenant, and what they may do (issue #253). The web app reads it to guard
its routes and hide actions; the API enforces every permission on its own. `PUT /v1/me/locale` saves the caller's
language (issue #240).

`/v1/api-keys`: a tenant admin makes, lists and revokes the keys of the tenant's own systems (issue #399, ADR-0024).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited, not_audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import no_planning_data, whole_tenant
from horizon.core.http.errors import Forbidden
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import no_permission_needed, require_permission
from horizon.core.http.resources import Cache, Database
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.identity.application import keys, preferences
from horizon.modules.identity.domain.keys import (
    MAX_DAYS,
    MAX_NAME,
    ApiKeyLimitReached,
    ApiKeyNotFound,
    InvalidApiKey,
    KeyInfo,
)
from horizon.modules.identity.domain.preferences import Locale
from horizon.modules.tenancy import api as tenancy

router = api_router(tags=["identity"])
OWN_PROFILE = Depends(no_planning_data("the caller's own profile"))


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ActiveTenantOut(_Model):
    id: UUID
    name: str


class MeOut(_Model):
    user_id: str = Field(description="The identity provider's subject, or the API key's id: opaque and stable")
    display_name: str | None = Field(
        description="The user's name; null when the access token was issued without the `profile` scope"
    )
    tenant: ActiveTenantOut = Field(description="The tenant the access token or API key was issued for")
    roles: list[str] = Field(description="The caller's roles, in order; an API key has none")
    permissions: list[Permission] = Field(description="Every permission the caller holds, in order")
    locale: Locale | None = Field(
        description="The language the user chose in this tenant; null until they choose one, and for an API key"
    )
    data_scope: tenancy.DataScopeOut = Field(
        description="The part of the planning data that the caller may see and edit; no limits: the whole tenant"
    )


class LocaleChoice(_Model):
    locale: Locale = Field(description="The language of the web app for this user")


@router.get(
    "/me",
    dependencies=[Depends(no_permission_needed("it describes only the caller, whatever their roles")), OWN_PROFILE],
)
@raises(tenancy.TenantNotFound)
async def read_me(identity: Identity, database: Database, cache: Cache) -> MeOut:
    """The signed-in caller, their active tenant, their roles and what those roles allow. Any valid access token
    or API key may call it, also a token with no role, which gets no permissions."""
    tenant = await tenancy.get_tenant(database, identity.tenant, cache)
    locale = None if identity.is_key else await preferences.get_locale(database, identity.tenant, identity.user_id)
    scope = None if identity.is_key else await tenancy.data_scope_of(database, identity.tenant, identity.user_id)
    return MeOut(
        user_id=identity.user_id,
        display_name=identity.display_name,
        tenant=ActiveTenantOut(id=tenant.id, name=tenant.name),
        roles=sorted(identity.roles),
        permissions=sorted(identity.permissions),
        locale=locale,
        data_scope=tenancy.DataScopeOut.of(scope),
    )


@router.put(
    "/me/locale",
    dependencies=[
        Depends(no_permission_needed("it changes only the caller's own language, whatever their roles")),
        OWN_PROFILE,
    ],
)
@not_audited("a display preference of the caller, which changes no business data")
@raises(Forbidden)
async def update_my_locale(body: LocaleChoice, identity: Identity, database: Database) -> LocaleChoice:
    """Save the signed-in user's language in their active tenant. An API key has no profile: `403 forbidden`."""
    if identity.is_key:
        raise Forbidden("an API key has no language to save")
    await preferences.set_locale(database, identity.tenant, identity.user_id, body.locale)
    return body


class ApiKeyIn(_Model):
    name: str = Field(min_length=1, max_length=MAX_NAME, description="Which system uses the key, for the admins")
    permissions: list[Literal["data.read", "data.ingest", "forecast_runs.start"]] = Field(
        min_length=1, max_length=3, description="What the key may do; only permissions you hold"
    )
    expires_in_days: int = Field(default=MAX_DAYS, ge=1, le=MAX_DAYS, description="When the key stops working")


class ApiKeyOut(_Model):
    id: UUID
    name: str
    permissions: list[Permission]
    created_by: str = Field(description="The id of the user who made it")
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = Field(description="Null while it is not revoked")

    @classmethod
    def of(cls, key: KeyInfo) -> ApiKeyOut:
        return cls(
            id=key.id,
            name=key.name,
            permissions=sorted(key.permissions),
            created_by=key.created_by,
            created_at=key.created_at,
            expires_at=key.expires_at,
            revoked_at=key.revoked_at,
        )


class NewApiKeyOut(ApiKeyOut):
    key: str = Field(description="Send it as `Authorization: Bearer <key>`. Shown once: it cannot be read again")


# A key has no data scope, so a limited caller, who could make one that sees everything, manages none.
MANAGE = Depends(require_permission(Permission.API_KEYS_MANAGE))


@router.post(
    "/api-keys",
    status_code=201,
    response_model=NewApiKeyOut,
    dependencies=[
        MANAGE,
        Depends(whole_tenant),
        Depends(not_idempotent("the answer carries the key, which is never stored; a retry makes another")),
    ],
)
@audited("api_key.created")
@raises(InvalidApiKey, ApiKeyLimitReached)
async def create_api_key(body: ApiKeyIn, identity: Identity, actor: Caller, database: Database) -> Response:
    """An API key for one of the tenant's own systems, shown in this answer only. It acts for this tenant, with the
    permissions given here, until it expires or is revoked. At most 20 keys work at a time."""
    new = await keys.create_key(
        database,
        identity.tenant,
        name=body.name,
        permissions=[Permission(name) for name in body.permissions],
        days=body.expires_in_days,
        held=identity.permissions,
        actor=actor,
    )
    out = NewApiKeyOut(**ApiKeyOut.of(new.info).model_dump(), key=new.text)
    return JSONResponse(out.model_dump(mode="json"), status_code=201, headers={"Cache-Control": "no-store"})


@router.get("/api-keys", dependencies=[MANAGE, Depends(whole_tenant)])
@raises()
async def list_api_keys(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[ApiKeyOut]:
    """The tenant's keys, the newest first, expired and revoked ones included. Never the keys themselves."""
    found, cursor = await keys.list_keys(database, identity.tenant, page)
    return CursorPage(items=[ApiKeyOut.of(key) for key in found], next_cursor=cursor)


@router.delete(
    "/api-keys/{key_id}", status_code=204, response_class=Response, dependencies=[MANAGE, Depends(whole_tenant)]
)
@audited("api_key.revoked")
@raises(ApiKeyNotFound)
async def revoke_api_key(key_id: UUID, identity: Identity, actor: Caller, database: Database) -> Response:
    """Revoke a key: it stops working within 30 seconds. Revoking it again changes nothing."""
    await keys.revoke_key(database, identity.tenant, key_id, actor=actor)
    return Response(status_code=204)
