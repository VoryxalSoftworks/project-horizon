"""What the API reads a data scope with: `app.state.find_scope_versions` (`horizon.core.http.data_scope`)."""

from __future__ import annotations

from uuid import UUID

from fastapi import Request

from horizon.core.data_scope import DataScope, Dimension
from horizon.core.http.identity import RequestIdentity
from horizon.core.tenancy import TenantContext
from horizon.modules.planning.application.scope_versions import find_scope_versions
from horizon.modules.planning.workflows.grid_load_starter import start_hierarchy_load


async def scope_versions(request: Request, identity: RequestIdentity, scope: DataScope) -> dict[Dimension, UUID]:
    state = request.app.state

    async def start(context: TenantContext, version_id: UUID) -> None:
        await start_hierarchy_load(state.tenant_workflows, context, version_id)

    return await find_scope_versions(state.unit_of_work, identity.tenant, scope, start)
