"""Loading the sample data (issue #49): the operator's request, and the steps the scheduler takes after it.

The files go through the ingestion pipeline like any tenant's, so nothing here writes a table of another module. No
state is kept: each step reads what the tenant has. Every id is derived from the tenant's (`domain.sample`), so a
repeated or interrupted load finds its own uploads, batches and run and makes nothing twice.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Literal, Protocol
from uuid import UUID

from horizon.core.canonical.contracts import CONTRACTS, Grain
from horizon.core.http.pagination import PageParams
from horizon.core.schedules import put_due
from horizon.core.tenancy import TenantContext
from horizon.core.tenant_status import tenant_is_active
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.catalog import api as catalog
from horizon.modules.ingestion import api as ingestion
from horizon.modules.trials.domain import sample
from horizon.modules.trials.domain.errors import SampleDataRefused, SampleLoadFailed

logger = logging.getLogger("horizon.trials")

SAMPLE_KIND = "sample-load"  # in core.due_work, one row a tenant
SAMPLE_ITEM = "sample"
STEP = timedelta(seconds=5)  # until the next look: the scheduler's next tick
MAX_QUIET_ATTEMPTS = 3  # of one file's workflow: a later one still runs, and also counts as a failed step
_ACTOR = audit.Actor.system(SAMPLE_KIND)
_PAGE = PageParams(len(sample.DATASETS) + 1, None)  # enough to see one upload that is not the sample's
# The keys of the sample's rows. Every row has the same demand type, so it is no part of the grain.
_KEYS = {
    "demand_history": frozenset({"item_code", "location_code", "customer_code", "channel_code"}),
    "inventory_snapshot": frozenset({"item_code", "location_code"}),
}

RunProgress = Literal["absent", "running", "done", "failed"]


class SampleFiles(Protocol):
    async def sizes(self, context: TenantContext) -> Mapping[str, int] | None:
        """The bytes of each dataset's file once all of them are in the tenant's lake prefix. None while they are
        being written: asking starts that. Raises `SampleLoadFailed` after an attempt that failed, having started
        another."""
        ...


class Forecasts(Protocol):
    """The tenant's first forecast run (forecasting's `FirstRuns`)."""

    async def progress(self, context: TenantContext, run_id: UUID, now: datetime) -> RunProgress:
        """`done` once any run of the scope is published."""
        ...

    async def start(
        self,
        context: TenantContext,
        run_id: UUID,
        *,
        snapshot_id: UUID,
        inventory_snapshot_id: UUID,
        actor: audit.Actor,
    ) -> None: ...


async def request_sample(
    unit_of_work: UnitOfWork, context: TenantContext, *, actor: audit.Actor, now: datetime
) -> None:
    """Ask for the sample data. The scheduler loads it and ends with a published forecast. Asking again changes
    nothing that is loaded. Raises `SampleDataRefused` for a tenant that is not active or has data of its own."""
    if not await tenant_is_active(unit_of_work, context):
        raise SampleDataRefused("the tenant is not active")
    if await _uploads(unit_of_work, context) is None:
        raise SampleDataRefused("the tenant has data of its own; sample data goes only to an empty tenant")
    async with unit_of_work.transaction(context) as connection:
        await audit.record(
            connection, context.tenant_id, actor, "sample_data.requested", target=("tenant", context.tenant_id)
        )
        await put_due(connection, context.tenant_id, SAMPLE_KIND, SAMPLE_ITEM, now)


async def advance_sample(
    unit_of_work: UnitOfWork,
    starter: ingestion.WorkflowStarter,
    files: SampleFiles,
    forecasts: Forecasts,
    context: TenantContext,
    now: datetime,
) -> datetime | None:
    """Take the next step of the load, and say when to look again: None once a forecast is published, or once the
    tenant has data of its own. Raises `SampleLoadFailed` when a step ended badly."""
    uploads = await _uploads(unit_of_work, context)
    if uploads is None:
        logger.warning("sample load ended: the tenant has data of its own")
        return None
    if not uploads:
        sizes = await files.sizes(context)
        if sizes is not None:
            await _record(unit_of_work, context, sizes)
        return now + STEP
    if not await _inspected(unit_of_work, starter, context, uploads):
        return now + STEP
    for phase in sample.PHASES:
        if not await _committed(unit_of_work, starter, context, {name: uploads[name] for name in phase}):
            return now + STEP
    return await _forecast(unit_of_work, forecasts, context, uploads, now)


async def _uploads(unit_of_work: UnitOfWork, context: TenantContext) -> dict[str, ingestion.Upload] | None:
    """The sample's uploads by dataset, empty before they are recorded; None when the tenant has data of its own: any
    other upload, which every batch and snapshot comes from, or master data before the sample brought some."""
    names = {upload_id: name for name, upload_id in sample.upload_ids(context.tenant_id).items()}
    found, _ = await ingestion.list_uploads(unit_of_work, context, _PAGE)
    if any(upload.id not in names for upload in found):
        return None
    if not found and await catalog.has_master_data(unit_of_work, context):  # typed in, without a file
        return None
    return {names[upload.id]: upload for upload in found}


async def _record(unit_of_work: UnitOfWork, context: TenantContext, sizes: Mapping[str, int]) -> None:
    async with unit_of_work.transaction(context) as connection:  # all of them, or none
        for name, upload_id in sample.upload_ids(context.tenant_id).items():
            await ingestion.record_placed_upload(
                connection, context, upload_id, filename=sample.file_name(name), size=sizes[name], actor=_ACTOR
            )


async def _inspected(
    unit_of_work: UnitOfWork,
    starter: ingestion.WorkflowStarter,
    context: TenantContext,
    uploads: Mapping[str, ingestion.Upload],
) -> bool:
    attempts: dict[str, int] = {}  # of what is not done
    for name, upload in uploads.items():
        if upload.status is ingestion.UploadStatus.REJECTED:
            raise SampleLoadFailed(f"the file of {name} was rejected")
        if upload.status is ingestion.UploadStatus.AWAITING_FILE:
            await ingestion.complete_upload(unit_of_work, starter, context, upload.id)
            attempts[name] = upload.run_attempt
    _check_attempts(attempts)
    return not attempts


async def _committed(
    unit_of_work: UnitOfWork,
    starter: ingestion.WorkflowStarter,
    context: TenantContext,
    uploads: Mapping[str, ingestion.Upload],
) -> bool:
    attempts: dict[str, int] = {}  # of what is not done
    for name, upload in uploads.items():
        status = None if upload.batch is None else upload.batch.status
        if status is ingestion.BatchStatus.COMMITTED:
            continue
        if status in (ingestion.BatchStatus.QUARANTINED, ingestion.BatchStatus.FAILED):
            raise SampleLoadFailed(f"the batch of {name} is {status.value}")
        saved = await ingestion.save_mapping(unit_of_work, context, upload.id, _mapping(name, upload), actor=_ACTOR)
        batch = await ingestion.start_ingestion(
            unit_of_work, starter, context, upload.id, dataset=name, mapping_id=saved.id, actor=_ACTOR
        )
        attempts[name] = batch.run_attempt
    _check_attempts(attempts)
    return not attempts


def _check_attempts(attempts: Mapping[str, int]) -> None:
    """A workflow that ran out of retries was started again by asking. One that needs many attempts is a failure to
    tell of, or the load would go on for ever without an alert. Only once all of them were asked for: a hierarchy
    batch is not done before the other two are."""
    failing = [dataset for dataset, attempt in attempts.items() if attempt > MAX_QUIET_ATTEMPTS]
    if failing:
        raise SampleLoadFailed(f"the workflow of {', '.join(failing)} keeps failing")


def _mapping(dataset: str, upload: ingestion.Upload) -> ingestion.ColumnMapping:
    """Each column as itself: the files have the canonical names."""
    known = set(CONTRACTS[dataset].names)
    return ingestion.ColumnMapping(
        dataset=dataset,
        columns={name: name for name in upload.header or () if name in known},
        grain=Grain(_KEYS[dataset], "week") if dataset in _KEYS else None,
    )


async def _forecast(
    unit_of_work: UnitOfWork,
    forecasts: Forecasts,
    context: TenantContext,
    uploads: Mapping[str, ingestion.Upload],
    now: datetime,
) -> datetime | None:
    run_id = sample.run_id(context.tenant_id)
    progress = await forecasts.progress(context, run_id, now)
    if progress == "done":
        logger.info("sample load finished", extra={"run_id": str(run_id)})
        return None
    if progress == "failed":
        raise SampleLoadFailed("the forecast run of the sample did not end in a published forecast")
    if progress == "absent":
        await forecasts.start(
            context,
            run_id,
            snapshot_id=await _snapshot(unit_of_work, context, uploads["demand_history"]),
            inventory_snapshot_id=await _snapshot(unit_of_work, context, uploads["inventory_snapshot"]),
            actor=_ACTOR,
        )
    return now + STEP


async def _snapshot(unit_of_work: UnitOfWork, context: TenantContext, upload: ingestion.Upload) -> UUID:
    assert upload.batch is not None  # committed
    batch = await ingestion.get_batch(unit_of_work, context, upload.batch.id)
    assert batch.snapshot_id is not None  # as every committed batch of facts
    return batch.snapshot_id
