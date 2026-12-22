"""Starts the upload workflows for a tenant, with a grant issued for each workflow's id (horizon.core.grants)."""

from __future__ import annotations

from collections.abc import Awaitable
from uuid import UUID

from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.grants import TenantGrants
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import start_tenant_workflow, workflow_id
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.ingestion.domain.uploads import Run, attempt_key
from horizon.modules.ingestion.workflows.uploads import (
    INGEST_TASK_QUEUE,
    INSPECT_KIND,
    STAGE_KIND,
    BatchInput,
    InspectUploadWorkflow,
    StageBatchWorkflow,
    UploadInput,
)


class TemporalStarter:
    """`WorkflowStarter` on Temporal. One id per upload, kind and attempt: a second start of the same attempt is a
    no-op that reports how that attempt's workflow is doing (`Run`).

    Grants get the default lifetime (24 hours), which covers every retry of the longest activity (about 2.6
    hours for staging) and time queued while the ingest workers are down.

    A server that cannot be reached raises `WorkflowsUnavailable` (503): the caller asks again later, and since
    each start is idempotent per upload, asking again is safe.
    """

    def __init__(
        self, client: Client, grants: TenantGrants, runs: StartedRuns, *, task_queue: str = INGEST_TASK_QUEUE
    ) -> None:
        self._client = client
        self._grants = grants
        self._runs = runs
        self._task_queue = task_queue

    async def start_inspection(self, context: TenantContext, upload_id: UUID, attempt: int) -> Run:
        key = attempt_key(upload_id, attempt)
        return await self._once(
            context,
            INSPECT_KIND,
            key,
            start_tenant_workflow(
                self._client,
                self._grants,
                self._runs,
                context,
                InspectUploadWorkflow.run,
                lambda grant: UploadInput(grant=grant, upload_id=str(upload_id)),
                kind=INSPECT_KIND,
                key=key,
                task_queue=self._task_queue,
            ),
        )

    async def start_staging(self, context: TenantContext, upload_id: UUID, batch_id: UUID, attempt: int) -> Run:
        key = attempt_key(upload_id, attempt)
        return await self._once(
            context,
            STAGE_KIND,
            key,
            start_tenant_workflow(
                self._client,
                self._grants,
                self._runs,
                context,
                StageBatchWorkflow.run,
                lambda grant: BatchInput(grant=grant, batch_id=str(batch_id)),
                kind=STAGE_KIND,
                key=key,
                task_queue=self._task_queue,
            ),
        )

    async def _once(self, context: TenantContext, kind: str, key: str, start: Awaitable[object]) -> Run:
        """Start an attempt's workflow; one already started for the same attempt reports its state instead."""
        try:
            try:
                await start
            except WorkflowAlreadyStartedError:
                pass
            else:
                return Run.STARTED
            handle = self._client.get_workflow_handle(workflow_id(str(context.tenant_id), kind, key))
            status = (await handle.describe()).status
        except RPCError as exc:
            if exc.status in _UNREACHABLE:
                raise WorkflowsUnavailable("background work cannot be started now; try again") from None
            raise
        except RuntimeError as exc:  # a lazy client that cannot connect (the SDK raises a bare RuntimeError)
            if str(exc).startswith("Failed client connect"):
                raise WorkflowsUnavailable("background work cannot be started now; try again") from None
            raise
        if status in (WorkflowExecutionStatus.RUNNING, WorkflowExecutionStatus.CONTINUED_AS_NEW, None):
            return Run.RUNNING
        if status is WorkflowExecutionStatus.COMPLETED:
            return Run.COMPLETED
        return Run.ENDED  # failed, timed out, terminated or canceled


_UNREACHABLE = (RPCStatusCode.UNAVAILABLE, RPCStatusCode.DEADLINE_EXCEEDED)
