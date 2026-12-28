"""The export workflow's activities, on the worker of `horizon-forecast-export` (issue #151)."""

from __future__ import annotations

import asyncio
from uuid import UUID

from temporalio import activity
from temporalio.exceptions import ApplicationError

from horizon.core.auditing import audited, not_audited
from horizon.core.clickhouse_loads import ProjectionMismatch
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext, current_tenant
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.forecasting.application import exports
from horizon.modules.forecasting.application.export_files import PlanRows, ReleaseRows, make_export
from horizon.modules.forecasting.domain.errors import ForecastingError
from horizon.modules.forecasting.workflows.export import FINISH, MAKE, ExportInput, FinishInput, MadeExport
from horizon.modules.ingestion.api import IngestionError

HEARTBEAT_SECONDS = 30


def _tenant() -> TenantContext:
    context = current_tenant()  # bound by the worker's interceptor from the verified grant
    if context is None:
        raise ApplicationError("no tenant context: activities run behind TenantGrantInterceptor", non_retryable=True)
    return context


async def _heartbeat() -> None:
    while True:
        activity.heartbeat()
        await asyncio.sleep(HEARTBEAT_SECONDS)


class ExportActivities:
    def __init__(
        self,
        unit_of_work: UnitOfWork,
        storage: ObjectStorage,
        plan_rows: PlanRows | None = None,
        release_rows: ReleaseRows | None = None,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._storage = storage
        self._plan_rows = plan_rows
        self._release_rows = release_rows

    @activity.defn(name=MAKE)
    @not_audited("writes the export's file in the lake; the export's end is audited")
    async def make(self, arg: ExportInput) -> MadeExport:
        beating = asyncio.create_task(_heartbeat())
        try:
            made = await make_export(
                self._unit_of_work,
                self._storage,
                _tenant(),
                UUID(arg.export_id),
                self._plan_rows,
                self._release_rows,
            )
        except (ForecastingError, IngestionError, ProjectionMismatch) as error:  # asking again cannot change them
            raise ApplicationError(str(error), type=error.code, non_retryable=True) from None
        finally:
            beating.cancel()
        return MadeExport(rows=made.rows, size=made.size, sha256=made.sha256)

    @activity.defn(name=FINISH)
    @audited("export.completed", "export.failed")
    async def finish(self, arg: FinishInput) -> str:
        made = arg.made
        try:
            status = await exports.finish_export(
                self._unit_of_work,
                _tenant(),
                UUID(arg.export_id),
                rows=None if made is None else made.rows,
                size=None if made is None else made.size,
                sha256=None if made is None else made.sha256,
                error_code=arg.error_code,
                actor=Actor.system(activity.info().workflow_id or "unknown"),
            )
        except ForecastingError as error:  # no such export: asking again cannot find it
            raise ApplicationError(str(error), type=error.code, non_retryable=True) from None
        return status.value
