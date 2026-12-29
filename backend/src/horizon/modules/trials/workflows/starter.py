"""Starting the files workflow and reading what it did: the scheduler's side."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime

from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from horizon.core.grants import TenantGrants
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import ACTIVITY_TIMEOUT, start_tenant_workflow, workflow_id
from horizon.core.workflows.runs import StartedRuns
from horizon.modules.ingestion.api import INGEST_TASK_QUEUE
from horizon.modules.trials.domain.errors import SampleLoadFailed
from horizon.modules.trials.workflows.files import FILES_KIND, SampleFilesInput, SampleFilesWorkflow

_KEY = "files"  # one id a tenant


class TemporalSampleFiles:
    """`application.sample.SampleFiles` on Temporal."""

    def __init__(self, client: Client, grants: TenantGrants, runs: StartedRuns) -> None:
        self._client = client
        self._grants = grants
        self._runs = runs

    async def sizes(self, context: TenantContext) -> Mapping[str, int] | None:
        handle = self._client.get_workflow_handle_for(
            SampleFilesWorkflow.run, workflow_id(str(context.tenant_id), FILES_KIND, _KEY)
        )
        try:
            described = await handle.describe()
            status = described.status
        except RPCError as error:
            if error.status != RPCStatusCode.NOT_FOUND:
                raise
            status = None
        if status is WorkflowExecutionStatus.COMPLETED:
            return await handle.result()
        if status is WorkflowExecutionStatus.RUNNING:
            # Files of 0.3 MB: one that takes longer retries, or waits for a worker. It goes on, and somebody is told.
            if datetime.now(UTC) - described.start_time > ACTIVITY_TIMEOUT:
                raise SampleLoadFailed(f"the workflow {FILES_KIND} still has not written the files of the sample")
            return None
        await self._start(context)
        if status is not None:
            raise SampleLoadFailed(f"the workflow {FILES_KIND} did not write the files of the sample; it runs again")
        return None

    async def _start(self, context: TenantContext) -> None:
        try:
            await start_tenant_workflow(
                self._client,
                self._grants,
                self._runs,
                context,
                SampleFilesWorkflow.run,
                lambda grant: SampleFilesInput(grant=grant),
                kind=FILES_KIND,
                key=_KEY,
                task_queue=INGEST_TASK_QUEUE,
                reuse_id=True,
            )
        except WorkflowAlreadyStartedError:  # by another scheduler
            pass
