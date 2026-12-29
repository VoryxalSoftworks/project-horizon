"""The activities of `PlanGridLoadWorkflow`, `HierarchyLoadWorkflow`, `PlanEditsWorkflow`, `PlanRetentionWorkflow`,
`PlanFreezeWorkflow` and `PlanAccuracyWorkflow`, bound to a worker's clients."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import audited, not_audited
from horizon.core.clickhouse import RETRYABLE, ClickHouse, ClickHouseError, TenantIdentities
from horizon.core.errors import HorizonError
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.core.workflows.conventions import TenantScoped
from horizon.core.workflows.projection_queue import heartbeats
from horizon.modules.audit.api import Actor
from horizon.modules.planning.application.apply_edits import apply_edits
from horizon.modules.planning.application.fva import SnapshotOfRun
from horizon.modules.planning.application.grid_load import LoadHistory, LoadRun, load_grid, load_hierarchy, load_history
from horizon.modules.planning.application.plan_retention import expire_plans
from horizon.modules.planning.application.versions import freeze_due_version
from horizon.modules.planning.domain.errors import GridNotReady, PlanVersionNotFound
from horizon.modules.planning.infrastructure.grid_loads_table import record_failure
from horizon.modules.planning.workflows.accuracy import MEASURE_PLANS
from horizon.modules.planning.workflows.edits import PLAN_EDITS, PlanEditsInput
from horizon.modules.planning.workflows.freeze import FREEZE_PLAN, PlanFreezeInput
from horizon.modules.planning.workflows.grid_load import GRID_LOAD, HIERARCHY_LOAD, GridLoadInput, HierarchyLoadInput
from horizon.modules.planning.workflows.plan_retention import EXPIRE_PLANS

logger = logging.getLogger(__name__)


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


class GridActivities:
    def __init__(
        self,
        unit_of_work: UnitOfWork,
        storage: ObjectStorage,
        clickhouse: ClickHouse,
        identities: TenantIdentities,
        load_run: LoadRun,
        load_history: LoadHistory,
        snapshot_of_run: SnapshotOfRun,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._storage = storage
        self._clickhouse = clickhouse
        self._identities = identities
        self._load_run = load_run
        self._load_history = load_history
        self._snapshot_of_run = snapshot_of_run

    @activity.defn(name=GRID_LOAD)
    @not_audited("copies a run's results and hierarchy versions, which their own events record, into the serving store")
    async def load(self, arg: GridLoadInput) -> None:
        context, version_id = _tenant(), UUID(arg.plan_version_id)
        await self._load(context, version_id)
        await self._load_past(context, version_id)

    @activity.defn(name=HIERARCHY_LOAD)
    @not_audited("copies a hierarchy version, which its own event records, into the serving store")
    async def load_hierarchy(self, arg: HierarchyLoadInput) -> None:
        try:
            async with heartbeats():
                await load_hierarchy(
                    self._unit_of_work,
                    self._clickhouse,
                    self._identities,
                    _tenant(),
                    UUID(arg.hierarchy_version_id),
                )
        except ClickHouseError as error:
            raise ApplicationError(str(error), type="clickhouse", non_retryable=error.code not in RETRYABLE) from None
        except HorizonError as error:
            raise ApplicationError(str(error), type=str(error.code), non_retryable=True) from None

    async def _load(self, context: TenantContext, version_id: UUID) -> None:
        async with self._failures(context, version_id), heartbeats():
            await self._load_grid(context, version_id)

    async def _load_grid(self, context: TenantContext, version_id: UUID) -> None:
        await load_grid(
            self._unit_of_work,
            self._storage,
            self._clickhouse,
            self._identities,
            context,
            version_id,
            load_run=self._load_run,
            beat=activity.heartbeat,
        )

    async def _load_past(self, context: TenantContext, version_id: UUID) -> None:
        """What the series sold, for the edits that are shared by it."""
        async with self._failures(context, version_id), heartbeats():
            await load_history(
                self._unit_of_work,
                self._storage,
                self._clickhouse,
                self._identities,
                context,
                version_id,
                load=self._load_history,
                beat=activity.heartbeat,
            )

    @asynccontextmanager
    async def _failures(self, context: TenantContext, version_id: UUID) -> AsyncIterator[None]:
        """What to do with the failure of a load: ask again, or record it as one for good."""
        try:
            yield
        except (ClickHouseError, HorizonError) as error:
            if isinstance(error, ClickHouseError) and error.code in RETRYABLE:
                # Busy, or the tenant's earlier load still runs.
                raise ApplicationError(str(error), type="clickhouse") from None
            code = "clickhouse" if isinstance(error, ClickHouseError) else str(error.code)
            if not isinstance(error, PlanVersionNotFound):  # there is no version to say it of
                async with self._unit_of_work.transaction(context) as connection:
                    await record_failure(connection, context.tenant_id, version_id, code)
            raise ApplicationError(str(error), type=code, non_retryable=True) from None

    @activity.defn(name=PLAN_EDITS)
    @not_audited("applies edits, each of which its own event recorded")
    async def apply_edits(self, arg: PlanEditsInput) -> None:
        context = _tenant()
        # The edits of a version made from an earlier one may come before its load, and would find no numbers.
        await self._load(context, UUID(arg.plan_version_id))
        history_later = False
        try:
            await self._load_past(context, UUID(arg.plan_version_id))
        except Exception as error:  # whatever it is, the edits that have no need of the history do not wait for it
            # One that is for good is recorded, and then those that need it fail.
            history_later = not (isinstance(error, ApplicationError) and error.non_retryable)
            logger.warning("the history of a plan's series was not loaded", exc_info=error)
        try:
            async with heartbeats():
                await apply_edits(
                    self._unit_of_work,
                    self._clickhouse,
                    self._identities,
                    context,
                    UUID(arg.plan_version_id),
                    arg.seq,
                    history_later=history_later,
                    beat=activity.heartbeat,
                )
        except GridNotReady as error:
            raise ApplicationError(str(error), type="history") from None
        except ClickHouseError as error:  # busy, or the tenant's earlier load still runs; else the edit has ended
            raise ApplicationError(str(error), type="clickhouse") from None

    @activity.defn(name=EXPIRE_PLANS)
    @audited("plan_version.expired", "plan_version.purged")
    async def expire(self, arg: TenantScoped) -> int:
        """The frozen plans deleted."""
        context = _tenant()
        try:
            async with heartbeats():
                expired = await expire_plans(
                    self._unit_of_work,
                    self._clickhouse,
                    await self._identities.reader(context.tenant_id),
                    await self._identities.retention(self._clickhouse.database),
                    context,
                    clock=datetime.now(UTC),
                    actor=Actor.system(activity.info().workflow_id or "unknown"),
                )
        except ClickHouseError as error:
            raise ApplicationError(str(error), type="clickhouse", non_retryable=error.code not in RETRYABLE) from None
        return expired.plans

    @activity.defn(name=FREEZE_PLAN)
    @audited("plan_version.frozen")
    async def freeze(self, arg: PlanFreezeInput) -> bool:
        """Whether it froze the version."""
        actor = Actor.system(activity.info().workflow_id or "unknown")
        return await freeze_due_version(self._unit_of_work, _tenant(), UUID(arg.plan_version_id), actor=actor)

    @activity.defn(name=MEASURE_PLANS)
    @not_audited("works out numbers from frozen plans and committed demand, which their own events record")
    async def measure(self, arg: TenantScoped) -> int:
        """The plans measured."""
        # Here, since the API imports this module and its image has no numpy.
        from horizon.modules.planning.application.fva_measure import Stores, measure_plans  # noqa: PLC0415

        stores = Stores(self._unit_of_work, self._storage, self._clickhouse, self._identities)
        try:
            async with heartbeats():
                return await measure_plans(
                    stores,
                    _tenant(),
                    now=datetime.now(UTC),
                    load=self._load_grid,
                    snapshot_of_run=self._snapshot_of_run,
                    beat=activity.heartbeat,
                )
        except ClickHouseError as error:
            raise ApplicationError(str(error), type="clickhouse", non_retryable=error.code not in RETRYABLE) from None
        except HorizonError as error:
            raise ApplicationError(str(error), type=str(error.code), non_retryable=True) from None
