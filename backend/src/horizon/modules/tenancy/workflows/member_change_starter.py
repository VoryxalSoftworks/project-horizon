"""Starting a member change's workflow: the API's side (issue #77). Imports nothing heavy."""

from __future__ import annotations

from uuid import UUID

from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TenantWorkflows, start_tenant_workflow
from horizon.modules.tenancy.domain.members import CHANGE_BUDGET
from horizon.modules.tenancy.workflows.member_change import (
    IDENTITY_TASK_QUEUE,
    MEMBER_CHANGE_KIND,
    MemberChangeInput,
    MemberChangeWorkflow,
)

_UNREACHABLE = (RPCStatusCode.UNAVAILABLE, RPCStatusCode.DEADLINE_EXCEEDED)


async def start_member_change(workflows: TenantWorkflows, context: TenantContext, change_id: UUID) -> None:
    """Start making the change. Starting it again starts nothing: its workflow goes on, or ended."""
    try:
        await start_tenant_workflow(
            workflows.client,
            workflows.grants,
            workflows.runs,
            context,
            MemberChangeWorkflow.run,
            lambda grant: MemberChangeInput(grant=grant, change_id=str(change_id)),
            kind=MEMBER_CHANGE_KIND,
            key=str(change_id),
            task_queue=IDENTITY_TASK_QUEUE,
            ttl=CHANGE_BUDGET,
        )
    except WorkflowAlreadyStartedError:
        pass
    except RPCError as exc:
        if exc.status in _UNREACHABLE:
            raise WorkflowsUnavailable("background work cannot be started now; try again") from None
        raise
