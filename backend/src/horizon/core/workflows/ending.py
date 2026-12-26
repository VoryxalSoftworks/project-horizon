"""The open workflows of one tenant, and ending them (issue #462, ADR-0028): the erasure of a tenant leaves none."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TENANT_ID

_LOOKS = 60  # a second apart: Temporal lists a change a moment after it was made


class WorkflowsStillOpen(Exception):
    """Workflows of the tenant did not end in time."""


async def open_workflows(client: Client, context: TenantContext) -> list[str]:
    """The ids of the tenant's open workflows. Raises `ValueError` for one whose id names another tenant."""
    query = f"{TENANT_ID.name} = '{context.tenant_id}' AND ExecutionStatus = 'Running'"
    found = [each.id async for each in client.list_workflows(query)]
    if any(not each.startswith(f"t-{context.tenant_id}:") for each in found):
        raise ValueError("a workflow is listed for the tenant and its id names another")
    return found


async def terminate_workflows(
    client: Client, context: TenantContext, *, pause: Callable[[float], Awaitable[object]] = asyncio.sleep
) -> int:
    """End every open workflow of the tenant, without letting it finish, and return how many there were. Raises
    `WorkflowsStillOpen`. Safe to repeat."""
    ended: set[str] = set()
    for _ in range(_LOOKS):
        found = await open_workflows(client, context)
        if not found:
            return len(ended)
        for each in found:
            try:
                await client.get_workflow_handle(each).terminate(reason="the tenant is being erased")
            except RPCError as error:
                if error.status != RPCStatusCode.NOT_FOUND:  # it ended by itself
                    raise
        ended.update(found)
        await pause(1.0)
    raise WorkflowsStillOpen("workflows of the tenant are still open: run the same command again")
