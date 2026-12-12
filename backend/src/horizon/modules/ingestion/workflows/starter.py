"""Starts the upload workflows for a tenant, with a grant issued for each workflow's id (horizon.core.grants)."""

from __future__ import annotations

from collections.abc import Awaitable
from uuid import UUID

from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.grants import TenantGrants
from horizon.core.http.errors import WorkflowsUnavailable
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import start_tenant_workflow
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
    """`WorkflowStarter` on Temporal. One id per upload and kind: a second start of the same upload is a no-op.

    Grants get the default lifetime (24 hours), which covers every retry of the longest activity (about 2.6
    hours for staging) and time queued while the ingest workers are down.

    A server that cannot be reached raises `WorkflowsUnavailable` (503): the caller asks again later, and since
    each start is idempotent per upload, asking again is safe.
    """

    def __init__(self, client: Client, grants: TenantGrants, *, task_queue: str = INGEST_TASK_QUEUE) -> None:
        self._client = client
        self._grants = grants
        self._task_queue = task_queue

    async def start_inspection(self, context: TenantContext, upload_id: UUID) -> None:
        await _once(
            start_tenant_workflow(
                self._client,
                self._grants,
                context,
                InspectUploadWorkflow.run,
                lambda grant: UploadInput(grant=grant, upload_id=str(upload_id)),
                kind=INSPECT_KIND,
                key=str(upload_id),
                task_queue=self._task_queue,
            )
        )

    async def start_staging(self, context: TenantContext, upload_id: UUID, batch_id: UUID) -> None:
        await _once(
            start_tenant_workflow(
                self._client,
                self._grants,
                context,
                StageBatchWorkflow.run,
                lambda grant: BatchInput(grant=grant, batch_id=str(batch_id)),
                kind=STAGE_KIND,
                key=str(upload_id),
                task_queue=self._task_queue,
            )
        )


_UNREACHABLE = (RPCStatusCode.UNAVAILABLE, RPCStatusCode.DEADLINE_EXCEEDED)


async def _once(start: Awaitable[object]) -> None:
    """Start a workflow; one already started for the same upload is fine."""
    try:
        await start
    except WorkflowAlreadyStartedError:
        pass
    except RPCError as exc:
        if exc.status in _UNREACHABLE:
            raise WorkflowsUnavailable("background work cannot be started now; try again") from None
        raise
    except RuntimeError as exc:  # a lazy client that cannot connect (the SDK raises a bare RuntimeError)
        if str(exc).startswith("Failed client connect"):
            raise WorkflowsUnavailable("background work cannot be started now; try again") from None
        raise
