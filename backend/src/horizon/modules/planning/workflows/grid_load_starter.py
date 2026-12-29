"""Starting the load of a plan version for the grid, and the applying of its edits: the API's side."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.grants import TenantGrant
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TenantScoped, TenantWorkflows, start_tenant_workflow
from horizon.core.workflows.projection_queue import PROJECTION_TASK_QUEUE
from horizon.modules.planning.workflows.edits import PLAN_EDITS_KIND, PlanEditsInput, PlanEditsWorkflow
from horizon.modules.planning.workflows.grid_load import (
    GRID_LOAD_BUDGET,
    GRID_LOAD_KIND,
    HIERARCHY_LOAD_KIND,
    GridLoadInput,
    HierarchyLoadInput,
    HierarchyLoadWorkflow,
    PlanGridLoadWorkflow,
)

logger = logging.getLogger(__name__)

START_SECONDS = 2  # the most a request waits for Temporal
_UNREACHABLE = (RPCStatusCode.UNAVAILABLE, RPCStatusCode.DEADLINE_EXCEEDED, RPCStatusCode.RESOURCE_EXHAUSTED)


async def start_grid_load(workflows: TenantWorkflows | None, context: TenantContext, plan_version_id: UUID) -> None:
    """Start the load, unless it is running. Raises WorkflowsUnavailable."""
    await _start(
        workflows,
        context,
        PlanGridLoadWorkflow.run,
        lambda grant: GridLoadInput(grant=grant, plan_version_id=str(plan_version_id)),
        kind=GRID_LOAD_KIND,
        key=str(plan_version_id),
    )


async def start_hierarchy_load(workflows: TenantWorkflows | None, context: TenantContext, version_id: UUID) -> None:
    """Start the load of a hierarchy version, unless it is running. Raises WorkflowsUnavailable."""
    await _start(
        workflows,
        context,
        HierarchyLoadWorkflow.run,
        lambda grant: HierarchyLoadInput(grant=grant, hierarchy_version_id=str(version_id)),
        kind=HIERARCHY_LOAD_KIND,
        key=str(version_id),
    )


async def start_edits(workflows: TenantWorkflows | None, context: TenantContext, version_id: UUID, seq: int) -> None:
    """Start applying the version's edits up to `seq`, unless that is running. Raises WorkflowsUnavailable."""
    await _start(
        workflows,
        context,
        PlanEditsWorkflow.run,
        lambda grant: PlanEditsInput(grant=grant, plan_version_id=str(version_id), seq=seq),
        kind=PLAN_EDITS_KIND,
        key=f"{version_id}.{seq}",
    )


async def try_start_edits(
    workflows: TenantWorkflows | None, context: TenantContext, version_id: UUID, seq: int
) -> None:
    """The same for a request that has its answer without it, which nothing here may turn into an error."""
    try:
        await start_edits(workflows, context, version_id, seq)
    except Exception as error:  # noqa: BLE001 - as said above
        extra = {"plan_version_id": str(version_id), "error": type(error).__name__}
        logger.warning("the applying of edits was not started", extra=extra)


async def _start[Input: TenantScoped](
    workflows: TenantWorkflows | None,
    context: TenantContext,
    run: Callable[[Any, Input], Awaitable[None]],
    build: Callable[[TenantGrant], Input],
    *,
    kind: str,
    key: str,
) -> None:
    if workflows is None:
        raise WorkflowsUnavailable("background work cannot be started here")
    try:
        async with asyncio.timeout(START_SECONDS):
            await start_tenant_workflow(
                workflows.client,
                workflows.grants,
                workflows.runs,
                context,
                run,
                build,
                kind=kind,
                key=key,
                task_queue=PROJECTION_TASK_QUEUE,
                ttl=GRID_LOAD_BUDGET,
                reuse_id=True,  # one that failed is asked for again
            )
    except WorkflowAlreadyStartedError:
        pass
    except TimeoutError:
        raise WorkflowsUnavailable("background work cannot be started now; try again") from None
    except RPCError as error:
        if error.status in _UNREACHABLE:
            raise WorkflowsUnavailable("background work cannot be started now; try again") from None
        raise
