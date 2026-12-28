"""Starting the workflow that makes a tenant's sign-in: the API's side (issue #37). Imports nothing heavy."""

from __future__ import annotations

from temporalio.service import RPCError, RPCStatusCode

from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TenantScoped, TenantWorkflows, start_tenant_workflow
from horizon.modules.tenancy.domain.sso import SSO_BUDGET
from horizon.modules.tenancy.workflows.member_change import IDENTITY_TASK_QUEUE
from horizon.modules.tenancy.workflows.sso_change import SSO_CHANGE_KIND, SsoChangeWorkflow

_UNREACHABLE = (RPCStatusCode.UNAVAILABLE, RPCStatusCode.DEADLINE_EXCEEDED)


async def start_sso_change(workflows: TenantWorkflows, context: TenantContext) -> None:
    """Start making what the tenant's rows ask for. Each request starts one: two at once run one after the other, and
    the second finds nothing left to do."""
    try:
        await start_tenant_workflow(
            workflows.client,
            workflows.grants,
            workflows.runs,
            context,
            SsoChangeWorkflow.run,
            lambda grant: TenantScoped(grant=grant),
            kind=SSO_CHANGE_KIND,
            key=str(uuid7()),
            task_queue=IDENTITY_TASK_QUEUE,
            ttl=SSO_BUDGET,
        )
    except RPCError as exc:
        if exc.status in _UNREACHABLE:
            raise WorkflowsUnavailable("background work cannot be started now; try again") from None
        raise
