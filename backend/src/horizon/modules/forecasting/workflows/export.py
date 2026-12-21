"""The export workflow (issue #151): make one export's file, then mark it ready or failed.

It runs on its own task queue, `horizon-forecast-export`, whose workers take at most two exports at a time
(02-data-platform §4.5), so exports never wait behind a forecast run or slow one down. Its id names the export
(`t-<tenant>:forecast-export:<export id>`), so an export is made once. Activities take the tenant from the verified
grant, never from the input.

This module imports nothing heavy, so the API can start the workflow: the activities are named here and defined
in `export_activities`, on the worker.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta

from temporalio import workflow
from temporalio.exceptions import ActivityError, ApplicationError

with workflow.unsafe.imports_passed_through():
    from horizon.core.workflows.conventions import ACTIVITY_TIMEOUT, RETRY_POLICY, TenantScoped

EXPORT_TASK_QUEUE = "horizon-forecast-export"
EXPORT_KIND = "forecast-export"  # the workflow's type and the `kind` of its id
MAKE, FINISH = "forecasting.export.make", "forecasting.export.finish"
MAKE_ATTEMPT = timedelta(minutes=30)
MAKE_WINDOW = timedelta(hours=2)  # waiting for an export worker included
FINISH_WINDOW = timedelta(minutes=10)
EXPORT_BUDGET = MAKE_WINDOW + 2 * FINISH_WINDOW + timedelta(minutes=20)  # the grant's TTL: failing is finished too
HEARTBEAT_TIMEOUT = timedelta(minutes=2)
FAILED = "export_failed"  # the code of a failure that is not one of the module's errors
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")  # an error code (HorizonError.code), never a class name


def failure_code(error: ActivityError) -> str:
    """The code an export fails with: the module's error that `make` raised, or `FAILED` for anything else
    (retries spent, a timeout, an internal error), whose name is not shown."""
    cause = error.cause
    if isinstance(cause, ApplicationError) and cause.non_retryable and cause.type and _CODE.fullmatch(cause.type):
        return cause.type
    return FAILED


@dataclass(frozen=True, kw_only=True)
class ExportInput(TenantScoped):
    export_id: str


@dataclass(frozen=True, kw_only=True)
class MadeExport:
    rows: int
    size: int
    sha256: str


@dataclass(frozen=True, kw_only=True)
class FinishInput(TenantScoped):
    export_id: str
    made: MadeExport | None = None
    error_code: str | None = None


@workflow.defn(name=EXPORT_KIND)
class ForecastExportWorkflow:
    @workflow.run
    async def run(self, arg: ExportInput) -> str:
        """The export's status at the end: ready or failed."""
        try:
            made = await workflow.execute_activity(
                MAKE,
                arg,
                result_type=MadeExport,
                start_to_close_timeout=MAKE_ATTEMPT,
                schedule_to_close_timeout=MAKE_WINDOW,
                heartbeat_timeout=HEARTBEAT_TIMEOUT,
                retry_policy=RETRY_POLICY,
            )
            done = FinishInput(grant=arg.grant, export_id=arg.export_id, made=made)
        except ActivityError as error:
            done = FinishInput(grant=arg.grant, export_id=arg.export_id, error_code=failure_code(error))
        status: str = await workflow.execute_activity(
            FINISH,
            done,
            result_type=str,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            schedule_to_close_timeout=FINISH_WINDOW,
            retry_policy=RETRY_POLICY,
        )
        return status
