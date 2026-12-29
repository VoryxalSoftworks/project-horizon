"""The workflow that puts the sample's files in a tenant's lake prefix.

It runs on the ingest queue: only a worker may write a tenant's files without a pre-signed URL, and only the worker's
image has them. The scheduler records the uploads afterwards, with the sizes this returns.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from temporalio import activity, workflow
from temporalio.exceptions import ApplicationError

with workflow.unsafe.imports_passed_through():
    from horizon.core.auditing import not_audited
    from horizon.core.platform.object_storage import ObjectStorage
    from horizon.core.tenancy import current_tenant
    from horizon.core.workflows.conventions import ACTIVITY_TIMEOUT, RETRY_POLICY, TenantScoped
    from horizon.modules.ingestion import api as ingestion
    from horizon.modules.trials.domain.sample import file_name, upload_ids

FILES_KIND = "sample-files"


@dataclass(frozen=True, kw_only=True)
class SampleFilesInput(TenantScoped):
    pass


class SampleFileActivities:
    def __init__(self, storage: ObjectStorage, directory: Path | None) -> None:
        self._storage = storage
        self._directory = directory

    @activity.defn(name="trials.place_sample_files")
    @not_audited("the request is audited (sample_data.requested), and each file's upload when it is recorded")
    async def place(self, arg: SampleFilesInput) -> dict[str, int]:
        """Write every file, over what an earlier attempt wrote; return each dataset's bytes."""
        context = current_tenant()  # bound by the worker's interceptor from the verified grant
        if context is None:
            raise ApplicationError(
                "no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True
            )
        if self._directory is None:
            raise ApplicationError("this worker has no sample data (HORIZON_SAMPLE_DATA_DIR)", non_retryable=True)
        sizes: dict[str, int] = {}
        for dataset, upload_id in upload_ids(context.tenant_id).items():
            path = self._directory / file_name(dataset)
            try:
                body = path.open("rb")
            except FileNotFoundError:
                raise ApplicationError(f"the sample has no {path.name}", non_retryable=True) from None
            with body:
                await ingestion.place_upload(self._storage, context, upload_id, body)
            sizes[dataset] = path.stat().st_size
        return sizes


@workflow.defn(name=FILES_KIND)
class SampleFilesWorkflow:
    @workflow.run
    async def run(self, arg: SampleFilesInput) -> dict[str, int]:
        return await workflow.execute_activity_method(
            SampleFileActivities.place, arg, start_to_close_timeout=ACTIVITY_TIMEOUT, retry_policy=RETRY_POLICY
        )


class WorkerResources(Protocol):
    """What the worker gives activities (horizon.entrypoints.worker.Resources)."""

    @property
    def storage(self) -> ObjectStorage: ...

    @property
    def sample_data(self) -> Path | None: ...


def worker_activities(resources: WorkerResources) -> Sequence[Callable[..., Any]]:
    """The activities of the ingest queue, bound to the worker's lake client and the image's files."""
    return (SampleFileActivities(resources.storage, resources.sample_data).place,)
