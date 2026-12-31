"""The upload workflows: inspect a received file, then stage it as a canonical batch, check its quality and
commit it into a snapshot or into the catalog (02-data-platform §2).

Both run on the `horizon-ingest` task queue, so the pods that parse tenants' files can be isolated from
the rest (08-multi-tenancy-and-security §8). Each workflow id names the upload (`t-<tenant>:<kind>:<upload>`)
and is never reused, so one upload is inspected once and staged once. Activities take the tenant from the
verified grant (`current_tenant()`), never from the input.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from horizon.core.auditing import audited, not_audited
    from horizon.core.clickhouse import RETRYABLE, ClickHouse, ClickHouseError, TenantIdentities
    from horizon.core.clickhouse_loads import ProjectionMismatch
    from horizon.core.platform.object_storage import ObjectStorage
    from horizon.core.tenancy import TenantContext, current_tenant
    from horizon.core.unit_of_work import UnitOfWork
    from horizon.core.workflows.conventions import ACTIVITY_TIMEOUT, RETRY_POLICY, TenantScoped
    from horizon.core.workflows.projection_queue import (
        LOAD_ATTEMPT,
        LOAD_HEARTBEAT_TIMEOUT,
        LOAD_RETRY,
        LOAD_WINDOW,
        PROJECTION_TASK_QUEUE,
        heartbeats,
    )
    from horizon.modules.audit.api import Actor
    from horizon.modules.catalog.api import (
        CatalogError,
        InvalidAttributes,
        InvalidDataset,
        InvalidHierarchy,
        MasterDataRejected,
    )
    from horizon.modules.ingestion.application.balances import load_balances, tell_balances
    from horizon.modules.ingestion.application.processing import inspect_upload, stage_batch
    from horizon.modules.ingestion.application.quality import validate_batch
    from horizon.modules.ingestion.application.readiness import profile_snapshot
    from horizon.modules.ingestion.application.retention import retain_snapshots
    from horizon.modules.ingestion.application.serving import load_history
    from horizon.modules.ingestion.application.snapshots import (
        commit_batch,
        demand_snapshot_of,
        inventory_snapshot_of,
    )
    from horizon.modules.ingestion.domain.errors import IngestionError
    from horizon.modules.ingestion.domain.uploads import UPLOAD_URL_TTL, BatchStatus

INGEST_TASK_QUEUE = "horizon-ingest"
# Each activity uses up to about 1 GB of memory: a whole file of MAX_ROWS rows, or, for a larger one, the process that
# reads it or a piece of it. One process takes this many at once, so a burst of uploads waits in Temporal instead of
# ending the process for lack of memory, which would fail every tenant's files in it. More load means more pods.
MAX_CONCURRENT_FILES = 4
# Each is the workflow's type and the `kind` of its id: a grant names both, and activities check them.
INSPECT_KIND = "upload-inspect"
STAGE_KIND = "upload-stage"
LOAD_HISTORY = "ingestion.load_history"
# One attempt to stage, check or commit the largest accepted file, a Parquet extract of hundreds of millions of rows,
# takes less than this. These heartbeat, so a lost worker is noticed after LOAD_HEARTBEAT_TIMEOUT, not after this.
BATCH_TIMEOUT = timedelta(minutes=30)
# What follows a commit. The sweep of old files counts on it (`application.retention.SWEEP_LEASE`).
FOLLOW_UP_TIMEOUT = timedelta(minutes=15)
# Inspection waits for a file that has not arrived while its URL still works (FileNotYetReceived), then
# rejects it: retries without a count limit, bounded by the URL's lifetime plus one attempt.
INSPECT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2), backoff_coefficient=2.0, maximum_interval=timedelta(seconds=30)
)
INSPECT_WINDOW = UPLOAD_URL_TTL + ACTIVITY_TIMEOUT


@dataclass(frozen=True, kw_only=True)
class UploadInput(TenantScoped):
    upload_id: str


@dataclass(frozen=True, kw_only=True)
class BatchInput(TenantScoped):
    batch_id: str


def _actor() -> Actor:
    """Who an activity acts for: its workflow. The request that started it has its own event, by its user."""
    return Actor.system(activity.info().workflow_id or "unknown")


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:  # not an assert: `python -O` would drop it
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


class IngestionActivities:
    """The activities, holding the worker's database and lake clients."""

    def __init__(self, unit_of_work: UnitOfWork, storage: ObjectStorage, *, serves: bool = False) -> None:
        self._unit_of_work = unit_of_work
        self._storage = storage
        self._serves = serves  # this environment has ClickHouse

    @activity.defn(name="ingestion.inspect")
    @audited("upload.inspected", "upload.rejected")
    async def inspect(self, arg: UploadInput) -> str:
        try:
            upload = await inspect_upload(
                self._unit_of_work, self._storage, _tenant(), UUID(arg.upload_id), actor=_actor()
            )
        except IngestionError as error:
            raise _final(error) from None
        return upload.status.value

    @activity.defn(name="ingestion.stage")
    @audited("batch.staged", "batch.failed")
    async def stage(self, arg: BatchInput) -> str:
        try:
            async with heartbeats():
                batch = await stage_batch(
                    self._unit_of_work, self._storage, _tenant(), UUID(arg.batch_id), actor=_actor()
                )
        except IngestionError as error:
            raise _final(error) from None
        return batch.status.value

    @activity.defn(name="ingestion.validate")
    @audited("batch.validated", "batch.quarantined")
    async def validate(self, arg: BatchInput) -> str:
        try:
            async with heartbeats():
                batch = await validate_batch(
                    self._unit_of_work, self._storage, _tenant(), UUID(arg.batch_id), actor=_actor()
                )
        except IngestionError as error:
            raise _final(error) from None
        return batch.status.value

    @activity.defn(name="ingestion.commit")
    @audited("snapshot.created", "master_data.loaded", "batch.failed")
    async def commit(self, arg: BatchInput) -> str:
        try:
            async with heartbeats():
                batch = await commit_batch(
                    self._unit_of_work, self._storage, _tenant(), UUID(arg.batch_id), actor=_actor()
                )
        except (IngestionError, InvalidAttributes, InvalidDataset, InvalidHierarchy) as error:
            raise _final(error) from None
        except MasterDataRejected as error:
            # A row the database's checks refuse (SQLSTATE classes 22 and 23) is refused again; anything else, a
            # lost connection or a deadlock, is worth another attempt.
            if (error.sqlstate or "")[:2] not in ("22", "23"):
                raise
            raise _final(error) from None
        return batch.status.value

    @activity.defn(name="ingestion.profile")
    @not_audited("numbers derived from a committed snapshot, for the readiness score")
    async def profile(self, arg: BatchInput) -> None:
        try:
            await profile_snapshot(self._unit_of_work, self._storage, _tenant(), UUID(arg.batch_id))
        except IngestionError as error:
            raise _final(error) from None

    @activity.defn(name="ingestion.retain")
    @audited("demand_snapshot.removed", "inventory_snapshot.removed")
    async def retain(self, arg: BatchInput) -> int:
        try:
            retained = await retain_snapshots(
                self._unit_of_work, self._storage, _tenant(), UUID(arg.batch_id), actor=_actor()
            )
        except IngestionError as error:
            raise _final(error) from None
        return retained.snapshots

    @activity.defn(name="ingestion.has_history")
    @not_audited("reads the batch and this worker's configuration")
    async def has_history(self, arg: BatchInput) -> bool:
        """Whether the batch made a demand or inventory snapshot to load into ClickHouse, in an environment that has
        it."""
        batch_id = UUID(arg.batch_id)
        try:
            snapshot = await demand_snapshot_of(self._unit_of_work, _tenant(), batch_id) or (
                await inventory_snapshot_of(self._unit_of_work, _tenant(), batch_id)
            )
        except IngestionError as error:
            raise _final(error) from None
        return self._serves and snapshot is not None


class HistoryActivities:
    """The load of a committed demand or inventory snapshot, for the workers of the projection queue,
    which hold ClickHouse."""

    def __init__(
        self, unit_of_work: UnitOfWork, storage: ObjectStorage, clickhouse: ClickHouse, identities: TenantIdentities
    ) -> None:
        self._unit_of_work = unit_of_work
        self._storage = storage
        self._clickhouse = clickhouse
        self._identities = identities

    @activity.defn(name=LOAD_HISTORY)
    @not_audited("copies a committed snapshot into the serving store; its creation is audited")
    async def load(self, arg: BatchInput) -> int:
        """The rows of the batch's demand snapshot, or the balances of its inventory snapshot's last day (#489), loaded
        and checked; 0 for a batch that made neither. A worker of the version before does not know the second: it
        loads nothing, and the next forecast run loads them."""
        stores = (self._storage, self._clickhouse, self._identities)
        try:
            async with heartbeats():
                batch_id = UUID(arg.batch_id)
                inventory = await inventory_snapshot_of(self._unit_of_work, _tenant(), batch_id)
                if inventory is not None:
                    loaded_rows = await load_balances(*stores, _tenant(), inventory, activity.heartbeat)
                    await tell_balances(self._unit_of_work, _tenant(), inventory)
                    return loaded_rows
                snapshot = await demand_snapshot_of(self._unit_of_work, _tenant(), batch_id)
                if snapshot is None:
                    return 0
                loaded = await load_history(*stores, _tenant(), snapshot, activity.heartbeat)
        except (IngestionError, ProjectionMismatch) as error:
            raise _final(error) from None
        except ClickHouseError as error:  # busy, or the tenant's earlier load still runs: retried
            retryable = error.code in RETRYABLE
            raise ApplicationError(str(error), type="clickhouse", non_retryable=not retryable) from None
        return loaded.rows


def _final(error: IngestionError | CatalogError | ProjectionMismatch) -> ApplicationError:
    """A domain error as a failure Temporal does not retry: asking again cannot change it (no upload or batch of
    this tenant has that id, or the catalog refuses the batch's rows). The message carries nothing from the file."""
    return ApplicationError(str(error), type=error.code, non_retryable=True)


@workflow.defn(name=INSPECT_KIND)
class InspectUploadWorkflow:
    @workflow.run
    async def run(self, arg: UploadInput) -> str:
        return await workflow.execute_activity_method(
            IngestionActivities.inspect,
            arg,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            schedule_to_close_timeout=INSPECT_WINDOW,
            retry_policy=INSPECT_RETRY,
        )


@workflow.defn(name=STAGE_KIND)
class StageBatchWorkflow:
    @workflow.run
    async def run(self, arg: BatchInput) -> str:
        status = await workflow.execute_activity_method(
            IngestionActivities.stage,
            arg,
            start_to_close_timeout=BATCH_TIMEOUT,
            heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
            retry_policy=RETRY_POLICY,
        )
        # A resumed attempt starts from the batch's state: one that already validated goes on to its commit. Only a
        # resumed attempt finds a validated batch here, so the patch never changes a history that exists.
        resumed = status == BatchStatus.VALIDATED.value and workflow.patched("resume-validated")
        if status != BatchStatus.STAGED.value and not resumed:
            return status
        if not resumed:
            status = await workflow.execute_activity_method(
                IngestionActivities.validate,
                arg,
                start_to_close_timeout=BATCH_TIMEOUT,
                heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
                retry_policy=RETRY_POLICY,
            )
            if status != BatchStatus.VALIDATED.value:
                return status
        status = await workflow.execute_activity_method(
            IngestionActivities.commit,
            arg,
            start_to_close_timeout=BATCH_TIMEOUT,
            heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
            retry_policy=RETRY_POLICY,
        )
        # Patched: a workflow that started before the readiness score replays without this activity.
        if status == BatchStatus.COMMITTED.value and workflow.patched("readiness-profile"):
            try:
                await workflow.execute_activity_method(
                    IngestionActivities.profile,
                    arg,
                    start_to_close_timeout=FOLLOW_UP_TIMEOUT,
                    retry_policy=RETRY_POLICY,
                )
            except ActivityError:  # the batch is committed; the next snapshot is profiled again
                workflow.logger.warning("the snapshot was not profiled for readiness")
        # Patched: a workflow that started before the retention replays without it.
        if status == BatchStatus.COMMITTED.value and workflow.patched("snapshot-retention"):
            try:
                await workflow.execute_activity_method(
                    IngestionActivities.retain, arg, start_to_close_timeout=FOLLOW_UP_TIMEOUT, retry_policy=RETRY_POLICY
                )
            except ActivityError:  # the batch is committed; the next commit of the grain retains again
                workflow.logger.warning("old snapshots were not retained")
        # Patched: a workflow that started before the load at commit replays without it. Last, since it may wait for
        # a load worker: everything else of the batch is done.
        if status == BatchStatus.COMMITTED.value and workflow.patched("history-load"):
            try:
                await self._load_history(arg)
            except ActivityError:  # the batch is committed; the next snapshot or a forecast run loads its files
                workflow.logger.warning("the snapshot was not loaded for browsing")
        return status

    async def _load_history(self, arg: BatchInput) -> None:
        if not await workflow.execute_activity_method(
            IngestionActivities.has_history, arg, start_to_close_timeout=ACTIVITY_TIMEOUT, retry_policy=RETRY_POLICY
        ):
            return
        await workflow.execute_activity(
            LOAD_HISTORY,
            arg,
            task_queue=PROJECTION_TASK_QUEUE,
            start_to_close_timeout=LOAD_ATTEMPT,
            schedule_to_close_timeout=LOAD_WINDOW,
            heartbeat_timeout=LOAD_HEARTBEAT_TIMEOUT,
            retry_policy=LOAD_RETRY,
        )
