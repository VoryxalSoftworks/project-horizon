"""HTTP routes of the identity module. Keep handlers thin.

`GET /v1/me`: who is signed in, in which tenant, and what they may do (issue #253). The web app reads it to guard
its routes and hide actions; the API enforces every permission on its own.
"""

from __future__ import annotations

from uuid import UUID

from fastapi import Depends
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import no_permission_needed
from horizon.core.http.resources import Cache, Database
from horizon.core.permissions import Permission, permissions_for
from horizon.modules.tenancy import api as tenancy

router = api_router(tags=["identity"])


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ActiveTenantOut(_Model):
    id: UUID
    name: str


class MeOut(_Model):
    user_id: str = Field(description="The identity provider's subject: opaque and stable")
    display_name: str | None = Field(
        description="The user's name; null when the access token was issued without the `profile` scope"
    )
    tenant: ActiveTenantOut = Field(description="The tenant the access token was issued for")
    roles: list[str] = Field(description="The caller's roles, in order")
    permissions: list[Permission] = Field(description="Every permission those roles grant, in order")


@router.get(
    "/me",
    dependencies=[Depends(no_permission_needed("it describes only the caller, whatever their roles"))],
)
@raises(tenancy.TenantNotFound)
async def read_me(identity: Identity, database: Database, cache: Cache) -> MeOut:
    """The signed-in caller, their active tenant, their roles and what those roles allow. Any valid access token
    may call it, also one with no role, which gets no permissions."""
    tenant = await tenancy.get_tenant(database, identity.tenant, cache)
    return MeOut(
        user_id=identity.user_id,
        display_name=identity.display_name,
        tenant=ActiveTenantOut(id=tenant.id, name=tenant.name),
        roles=sorted(identity.roles),
        permissions=sorted(permissions_for(identity.roles)),
    )
