"""HTTP routes of the forecasting module: exports of a completed forecast run (issue #151) and forecast run
schedules (issue #270, ADR-0020).

- The tenant comes only from the verified access token; another tenant's run or export is not found (404).
- Any role of the tenant reads forecasts, so any role exports and downloads them (08 §3, until the identity
  module's policy engine).
- A tenant admin or a planning admin saves or deletes a scope's schedule; any role reads them.
- The file never passes through the API: the download answers 307 to a link that lasts 60 seconds.
- This router imports nothing from the `ml` dependency group, which the API's image does not have: the API
  imports it directly, not through the module's `api.py`, which does.
"""

from __future__ import annotations

import datetime as dt
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Path, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.conventions import api_router
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.resources import Database, Lake, Workflows
from horizon.core.http.roles import PLANNING_ADMIN, TENANT_ADMIN, require_any_role, require_roles
from horizon.core.recurrence import Every, Recurrence
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Caller
from horizon.modules.forecasting.application import exports as service
from horizon.modules.forecasting.application import schedules
from horizon.modules.forecasting.domain.exports import ExportFormat, ExportKind, ExportRecord
from horizon.modules.forecasting.domain.schedules import InvalidSchedule, RunSchedule
from horizon.modules.forecasting.workflows.export_starter import start_export

router = api_router(tags=["forecasting"])


def _starter(workflows: Workflows) -> service.StartExport:
    async def start(context: TenantContext, export_id: UUID) -> None:
        await start_export(workflows.client, workflows.grants, context, export_id)

    return start


Starter = Annotated[service.StartExport, Depends(_starter)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExportRequest(_Model):
    kind: ExportKind = Field(
        description="`forecast`: history used, point forecast and range per series and period; "
        "`holdout`: error and bias by segment and lag range against seasonal naive"
    )
    format: ExportFormat = Field(description="`csv`, or `xlsx` for up to 1,048,575 rows under the header")


class ExportOut(_Model):
    id: UUID
    run_id: UUID
    kind: str
    format: str
    status: str = Field(description="queued, ready or failed")
    rows: int | None
    bytes: int | None
    sha256: str | None
    error_code: str | None = Field(description="Why it failed, for example `export_too_large`")
    created_at: datetime
    finished_at: datetime | None
    expires_at: datetime

    @classmethod
    def of(cls, export: ExportRecord) -> ExportOut:
        return cls(
            id=export.id,
            run_id=export.run_id,
            kind=export.kind.value,
            format=export.format.value,
            status=export.status.value,
            rows=export.rows,
            bytes=export.bytes,
            sha256=export.sha256,
            error_code=export.error_code,
            created_at=export.created_at,
            finished_at=export.finished_at,
            expires_at=export.expires_at,
        )


@router.post(
    "/forecast-runs/{run_id}/exports",
    status_code=202,
    response_model=ExportOut,
    dependencies=[
        Depends(require_any_role(action="export forecasts")),
        Depends(not_idempotent("safe to repeat: asking again returns the run's export of that kind and format")),
    ],
)
@audited("export.requested")
async def request_export(
    run_id: UUID, body: ExportRequest, identity: Identity, actor: Caller, database: Database, starter: Starter
) -> JSONResponse:
    """Make a file of a completed run in the background. Poll the export, then download it."""
    export = await service.request_export(
        database, starter, identity.tenant, run_id, body.kind, body.format, actor=actor
    )
    out = ExportOut.of(export).model_dump(mode="json")
    return JSONResponse(out, status_code=202, headers={"Location": f"/v1/exports/{export.id}"})


@router.get("/exports/{export_id}", dependencies=[Depends(require_any_role(action="read exports"))])
async def read_export(export_id: UUID, identity: Identity, database: Database) -> ExportOut:
    return ExportOut.of(await service.get_export(database, identity.tenant, export_id))


@router.get(
    "/exports/{export_id}/download",
    status_code=307,
    response_class=RedirectResponse,
    dependencies=[Depends(require_any_role(action="download exports"))],
)
async def download_export(
    export_id: UUID, identity: Identity, actor: Caller, database: Database, lake: Lake
) -> RedirectResponse:
    """A redirect to the file, by a link that lasts 60 seconds. Each download is audited."""
    link = await service.download_export(database, lake, identity.tenant, export_id, actor=actor)
    return RedirectResponse(link.url, status_code=307, headers={"Cache-Control": "no-store"})


SCHEDULERS = (TENANT_ADMIN, PLANNING_ADMIN)
ScopePath = Annotated[
    str, Path(pattern=r"^[a-z][a-z0-9_-]{0,63}$", description="The forecast scope, such as `default`")
]


class ScheduleIn(_Model):
    every: Every = Field(description="`daily`, or `weekly` on `weekday`")
    weekday: int | None = Field(default=None, ge=0, le=6, description="0 is Monday; only for `weekly`")
    time: dt.time = Field(description="Local time of the start, in `time_zone`, such as `06:00`")
    time_zone: str = Field(min_length=1, max_length=64, description="IANA time zone, such as `America/Sao_Paulo`")
    paused: bool = Field(default=False, description="A paused schedule starts nothing until it is saved unpaused")


class ScheduleOut(_Model):
    scope: str
    every: str
    weekday: int | None
    time: dt.time
    time_zone: str
    paused: bool
    updated_at: datetime

    @classmethod
    def of(cls, schedule: RunSchedule) -> ScheduleOut:
        recurrence = schedule.recurrence
        return cls(
            scope=schedule.scope,
            every=recurrence.every,
            weekday=recurrence.weekday,
            time=recurrence.at,
            time_zone=recurrence.time_zone,
            paused=schedule.paused,
            updated_at=schedule.updated_at,
        )


@router.put(
    "/forecast-schedules/{scope}",
    dependencies=[Depends(require_roles(*SCHEDULERS, action="schedule forecast runs"))],
)
@audited("forecast_schedule.saved")
async def save_schedule(
    scope: ScopePath, body: ScheduleIn, identity: Identity, actor: Caller, database: Database
) -> ScheduleOut:
    """Run the scope's forecast on a schedule. Each start repeats the scope's published run (configuration,
    horizon, grain) on the newest snapshot of its grain; a scope without a published run is skipped until it has
    one. Missed starts (the scheduler was down) give one run, not one per missed period."""
    try:
        recurrence = Recurrence(body.every, body.time, body.time_zone, body.weekday)
    except ValueError as error:
        raise InvalidSchedule(str(error)) from None
    saved = await schedules.save_schedule(
        database, identity.tenant, scope, recurrence, paused=body.paused, actor=actor, now=datetime.now(UTC)
    )
    return ScheduleOut.of(saved)


@router.get("/forecast-schedules", dependencies=[Depends(require_any_role(action="read forecast schedules"))])
async def list_schedules(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[ScheduleOut]:
    found, cursor = await schedules.list_schedules(database, identity.tenant, page)
    return CursorPage(items=[ScheduleOut.of(schedule) for schedule in found], next_cursor=cursor)


@router.delete(
    "/forecast-schedules/{scope}",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(require_roles(*SCHEDULERS, action="delete forecast schedules"))],
)
@audited("forecast_schedule.deleted")
async def delete_schedule(scope: ScopePath, identity: Identity, actor: Caller, database: Database) -> Response:
    """Stop the scope's schedule; runs it started go on."""
    await schedules.delete_schedule(database, identity.tenant, scope, actor=actor)
    return Response(status_code=204)
