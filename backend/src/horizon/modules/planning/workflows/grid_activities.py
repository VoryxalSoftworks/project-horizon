"""The activities of `PlanGridLoadWorkflow`, `PlanEditsWorkflow` and `PlanRetentionWorkflow`, bound to a
worker's clients."""

from __future__ import annotations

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
from horizon.modules.planning.application.grid_load import LoadRun, load_grid
from horizon.modules.planning.application.plan_retention import expire_plans
from horizon.modules.planning.domain.errors import PlanVersionNotFound
from horizon.modules.planning.infrastructure.grid_loads_table import record_failure
from horizon.modules.planning.workflows.edits import PLAN_EDITS, PlanEditsInput
from horizon.modules.planning.workflows.grid_load import GRID_LOAD, GridLoadInput
from horizon.modules.planning.workflows.plan_retention import EXPIRE_PLANS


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
    ) -> None:
        self._unit_of_work = unit_of_work
        self._storage = storage
        self._clickhouse = clickhouse
        self._identities = identities
        self._load_run = load_run

    @activity.defn(name=GRID_LOAD)
    @not_audited("copies a run's results and hierarchy versions, which their own events record, into the serving store")
    async def load(self, arg: GridLoadInput) -> None:
        await self._load(_tenant(), UUID(arg.plan_version_id))

    async def _load(self, context: TenantContext, version_id: UUID) -> None:
        try:
            async with heartbeats():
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
        try:
            async with heartbeats():
                await apply_edits(
                    self._unit_of_work,
                    self._clickhouse,
                    self._identities,
                    context,
                    UUID(arg.plan_version_id),
                    arg.seq,
                    beat=activity.heartbeat,
                )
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
