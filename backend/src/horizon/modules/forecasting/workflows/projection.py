"""The projection load of a completed run (issue #18): the step `ForecastRunWorkflow` runs before it publishes.
Its name, queue and windows are in `forecast_run`, which imports nothing heavy.

The queue also runs the projections' operations (issue #281, `retention`): the weekly retention pass and the
re-drive of one run's load.

It runs on its own task queue, `horizon-projection-load`, whose workers take at most four loads at a time (the
cluster cap of 02-data-platform §4.5); ClickHouse itself runs one load at a time per tenant (its batch profile),
so a tenant's second load waits and retries while other tenants' loads go on. The activity heartbeats every
30 s, also while a large part is being inserted, so a lost worker is noticed in minutes and a cancellation reaches
it.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import audited, not_audited
from horizon.core.clickhouse import RETRYABLE, ClickHouse, ClickHouseError, TenantIdentities
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.forecasting.application.projections import project_run, redrive_run
from horizon.modules.forecasting.application.retention import prune_projections
from horizon.modules.forecasting.domain.errors import ForecastingError
from horizon.modules.forecasting.workflows.forecast_run import ProjectInput
from horizon.modules.forecasting.workflows.retention import PRUNE, REDRIVE, RetentionInput
from horizon.modules.forecasting.workflows.run_input import PROJECT
from horizon.modules.ingestion.api import IngestionError

LOADS_AT_ONCE = 4  # per process: the cluster-wide cap of 02-data-platform §4.5 with one process
BEAT_EVERY_SECONDS = 30.0  # well inside the step's heartbeat timeout (forecast_run.LOAD_HEARTBEAT_TIMEOUT)


async def _beating() -> None:
    while True:
        await asyncio.sleep(BEAT_EVERY_SECONDS)
        activity.heartbeat()


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


class ProjectionActivities:
    def __init__(
        self,
        unit_of_work: UnitOfWork,
        storage: ObjectStorage,
        clickhouse: ClickHouse,
        identities: TenantIdentities,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._storage = storage
        self._clickhouse = clickhouse
        self._identities = identities

    @activity.defn(name=PROJECT)
    @not_audited("copies the run's own results into the serving store; the publication that follows is audited")
    async def project(self, arg: ProjectInput) -> int:
        """The forecast rows loaded."""
        activity.heartbeat()
        beats = asyncio.create_task(_beating())
        try:
            loaded = await project_run(
                self._unit_of_work,
                self._storage,
                self._clickhouse,
                self._identities,
                _tenant(),
                UUID(arg.run_id),
                beat=activity.heartbeat,
            )
        except (ForecastingError, IngestionError, ClickHouseError) as error:
            raise _final(error) from None
        finally:
            beats.cancel()
        return loaded.forecast_rows

    @activity.defn(name=REDRIVE)
    @audited("projection.reloaded")
    async def redrive(self, arg: ProjectInput) -> int:
        """The forecast rows of the run, loaded and checked."""
        activity.heartbeat()
        beats = asyncio.create_task(_beating())
        try:
            loaded = await redrive_run(
                self._unit_of_work,
                self._storage,
                self._clickhouse,
                self._identities,
                _tenant(),
                UUID(arg.run_id),
                actor=_actor(),
                beat=activity.heartbeat,
            )
        except (ForecastingError, IngestionError, ClickHouseError) as error:
            raise _final(error) from None
        finally:
            beats.cancel()
        return loaded.forecast_rows

    @activity.defn(name=PRUNE)
    @audited("projection.pruned")
    async def prune(self, arg: RetentionInput) -> int:
        """The runs pruned."""
        try:
            pruned = await prune_projections(
                self._unit_of_work,
                self._clickhouse,
                await self._identities.reader(_tenant().tenant_id),
                await self._identities.retention(self._clickhouse.database),
                _tenant(),
                now=datetime.fromisoformat(arg.now),
                actor=_actor(),
            )
        except (ForecastingError, IngestionError, ClickHouseError) as error:
            raise _final(error) from None
        return pruned.runs


def _actor() -> Actor:
    return Actor.system(activity.info().workflow_id or "unknown")


def _final(error: ForecastingError | IngestionError | ClickHouseError) -> ApplicationError:
    """Domain errors: asking again cannot change them. ClickHouse: busy, or the tenant's earlier load still runs,
    is retried."""
    if isinstance(error, ClickHouseError):
        return ApplicationError(str(error), type="clickhouse", non_retryable=error.code not in RETRYABLE)
    return ApplicationError(str(error), type=error.code, non_retryable=True)
