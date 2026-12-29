"""The console's routes for a tenant's feature flags (issue #549): every flag with who decided it, and the platform's
own decision, which wins over the tenant's.

The flags are defined in code, so this process shows those of its own version, with the defaults of the environment it
runs in: it is deployed with the API, and with the same `HORIZON_ENVIRONMENT`. The API and the workers follow a decision
within 60 seconds (`horizon.modules.tenancy.application.flags`).
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.preconditions import IfMatch, quoted
from horizon.modules.tenancy import api as tenancy
from horizon_console.identity import Caller, Tenant, platform_admin
from horizon_console.routes import PREFIX, Database

router = APIRouter(prefix=PREFIX, dependencies=[Depends(platform_admin)])

FlagKey = Annotated[str, Path(min_length=3, max_length=101, description="The flag's key, `<module>.<name>`")]


def _environment(request: Request) -> str:
    environment: str = request.app.state.settings.environment
    return environment


Environment = Annotated[str, Depends(_environment)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FlagOut(_Model):
    key: str = Field(description="`<module>.<name>`")
    description: str = Field(description="What the flag switches, in English as the code says it")
    expires: date = Field(description="By when the flag is removed from the code, or extended")
    enabled: bool = Field(description="Whether the flag is on for the tenant")
    decided_by: tenancy.DecidedBy
    environment: bool = Field(description="The default of this environment")
    tenant_choice: bool = Field(description="Whether the tenant may choose")
    tenant: bool | None = Field(description="The tenant's own choice; null: none, or it may not choose")
    platform: bool | None = Field(description="The platform's decision; null: none")
    version: str = Field(description="The platform decision's version: a change names it, quoted, in `If-Match`")

    @classmethod
    def of(cls, state: tenancy.FlagState) -> FlagOut:
        return cls(
            key=state.flag.key,
            description=state.flag.description,
            expires=state.flag.expires,
            enabled=state.decision.enabled,
            decided_by=state.decision.by,
            environment=state.environment,
            tenant_choice=state.flag.tenant_choice,
            tenant=state.tenant,
            platform=state.platform.enabled,
            version=state.platform.tag,
        )


class FlagsOut(_Model):
    flags: list[FlagOut] = Field(description="Every flag, in key order")


class FlagDecisionIn(_Model):
    enabled: bool | None = Field(description="On or off for the tenant; null gives the decision back")


@router.get("/tenants/{tenant_id}/feature-flags")
@raises(tenancy.TenantNotFound)
async def list_flags(context: Tenant, database: Database, environment: Environment) -> FlagsOut:
    """Every feature flag: whether it is on for the tenant, and who decided it."""
    await tenancy.get_tenant(database, context)  # 404 for a tenant that does not exist
    states = await tenancy.read_flag_states(database, context, environment)
    return FlagsOut(flags=[FlagOut.of(state) for state in states])


@router.put("/tenants/{tenant_id}/feature-flags/{key}")
@audited("platform_flag.changed")
@raises(tenancy.TenantNotFound, tenancy.TenantErased, tenancy.FlagNotFound)
async def decide_flag(
    key: FlagKey,
    body: FlagDecisionIn,
    context: Tenant,
    actor: Caller,
    database: Database,
    environment: Environment,
    version: IfMatch,
    response: Response,
) -> FlagOut:
    """Turn any flag on or off for the tenant, whatever it chose itself, or give the decision back. The tenant's log
    records it, with the decision it replaced."""
    await tenancy.get_tenant(database, context)
    state = await tenancy.decide_flag(
        database, context, key, body.enabled, environment, check_version=version.check, actor=actor
    )
    response.headers["ETag"] = quoted(state.platform.tag)
    return FlagOut.of(state)
