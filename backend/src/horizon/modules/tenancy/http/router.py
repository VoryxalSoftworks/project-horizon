"""HTTP routes of the tenancy module. Keep handlers thin.

`/v1/feature-flags`: the caller's tenant's feature flags, read by the web app at boot (10-frontend §6), and a
tenant admin's choice for a flag that allows one (issue #80). The API enforces each flag on its own; the web
app's copy only hides what is off.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Path
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import no_planning_data
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Cache, Database, RuntimeSettings
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.tenancy.application import flags as service
from horizon.modules.tenancy.domain.errors import FlagNotFound, FlagNotTenantChoice

router = api_router(
    tags=["tenancy"], dependencies=[Depends(no_planning_data("the tenant's members, sign-in and flags"))]
)

FlagKey = Annotated[str, Path(min_length=3, max_length=101, description="The flag's key, `<module>.<name>`")]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FlagOut(_Model):
    key: str = Field(description="`<module>.<name>`")
    enabled: bool


class FeatureFlagsOut(_Model):
    flags: list[FlagOut] = Field(description="Every flag, in key order")


class FlagChoice(_Model):
    enabled: bool = Field(description="Whether the flag is on for the tenant")


@router.get("/feature-flags", dependencies=[Depends(require_permission(Permission.DATA_READ))])
@raises()
async def read_feature_flags(
    identity: Identity, database: Database, cache: Cache, settings: RuntimeSettings
) -> FeatureFlagsOut:
    """Every feature flag and whether it is on for the caller's tenant."""
    states = await service.feature_flags(database, identity.tenant, settings.environment, cache)
    return FeatureFlagsOut(flags=[FlagOut(key=key, enabled=states[key]) for key in sorted(states)])


@router.put("/feature-flags/{key}", dependencies=[Depends(require_permission(Permission.FEATURE_FLAGS_MANAGE))])
@audited("feature_flag.changed")
@raises(FlagNotFound, FlagNotTenantChoice)
async def update_feature_flag(
    key: FlagKey, body: FlagChoice, identity: Identity, actor: Caller, database: Database, cache: Cache
) -> FlagOut:
    """Turn a flag on or off for the tenant. Only a tenant admin, and only for a flag that is a tenant's choice:
    `404 flag_not_found` for an unknown key, `409 flag_not_tenant_choice` for one set per environment."""
    await service.set_flag(database, identity.tenant, key, body.enabled, actor=actor, cache=cache)
    return FlagOut(key=key, enabled=body.enabled)
