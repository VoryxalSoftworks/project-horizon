"""HTTP routes of the forecasting module: exports of a completed forecast run (issue #151) and the tenant's
events for the calendar features (issue #98).

- The tenant comes only from the verified access token; another tenant's run or export is not found (404).
- Any role of the tenant reads forecasts, so any role exports and downloads them (08 §3, until the identity
  module's policy engine).
- The file never passes through the API: the download answers 307 to a link that lasts 60 seconds.
- Planning admins and demand planners record and delete events; any role reads them.
- This router imports nothing from the `ml` dependency group, which the API's image does not have: the API
  imports it directly, not through the module's `api.py`, which does.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.auditing import audited
from horizon.core.http.conventions import api_router
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.resources import Database, Lake, Workflows
from horizon.core.http.roles import DEMAND_PLANNER, PLANNING_ADMIN, require_any_role, require_roles
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Caller
from horizon.modules.forecasting.application import events as event_service
from horizon.modules.forecasting.application import exports as service
from horizon.modules.forecasting.domain.events import MAX_LOCATIONS, MAX_NAME, EventKind, EventRecord
from horizon.modules.forecasting.domain.exports import ExportFormat, ExportKind, ExportRecord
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


EVENT_WRITERS = (PLANNING_ADMIN, DEMAND_PLANNER)


class EventIn(_Model):
    kind: EventKind = Field(description="`holiday`, `promotion`, `campaign`, `closure` or `other`")
    name: str = Field(min_length=1, max_length=MAX_NAME, description="What the event is, for the planners")
    starts_on: date = Field(description="First day")
    ends_on: date = Field(description="Last day, at most a year after the first")
    location_codes: list[str] = Field(
        default_factory=list, max_length=MAX_LOCATIONS, description="Locations it applies to; empty for all"
    )


class EventOut(_Model):
    id: UUID
    kind: str
    name: str
    starts_on: date
    ends_on: date
    location_codes: list[str]
    recorded_at: datetime

    @classmethod
    def of(cls, event: EventRecord) -> EventOut:
        return cls(
            id=event.id,
            kind=event.kind.value,
            name=event.name,
            starts_on=event.starts_on,
            ends_on=event.ends_on,
            location_codes=list(event.location_codes),
            recorded_at=event.recorded_at,
        )


@router.post(
    "/events",
    status_code=201,
    response_model=EventOut,
    dependencies=[Depends(require_roles(*EVENT_WRITERS, action="record events"))],
)
@audited("event.recorded")
async def record_event(
    body: EventIn,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
) -> Response:
    """Record an event the tenant's forecast runs use as calendar features from now on. An event never changes:
    delete it and record another."""
    async with database.transaction(identity.tenant) as connection:

        async def create() -> Response:
            event = await event_service.record_event_in(
                connection,
                identity.tenant,
                body.kind,
                body.name,
                body.starts_on,
                body.ends_on,
                tuple(body.location_codes),
                actor=actor,
            )
            out = EventOut.of(event).model_dump(mode="json")
            return JSONResponse(out, status_code=201, headers={"Location": f"/v1/events/{event.id}"})

        return await idempotent.respond(connection, create)


@router.get("/events", dependencies=[Depends(require_any_role(action="read events"))])
async def list_events(
    identity: Identity,
    database: Database,
    page: Annotated[PageParams, Depends(page_params)],
    first: Annotated[date | None, Query(alias="from", description="Events that end on or after this day")] = None,
    last: Annotated[date | None, Query(alias="to", description="Events that start on or before this day")] = None,
) -> CursorPage[EventOut]:
    """The tenant's events that are not deleted, by first day."""
    events, cursor = await event_service.list_events(database, identity.tenant, first, last, page)
    return CursorPage(items=[EventOut.of(event) for event in events], next_cursor=cursor)


@router.get("/events/{event_id}", dependencies=[Depends(require_any_role(action="read events"))])
async def read_event(event_id: UUID, identity: Identity, database: Database) -> EventOut:
    return EventOut.of(await event_service.get_event(database, identity.tenant, event_id))


@router.delete(
    "/events/{event_id}",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(require_roles(*EVENT_WRITERS, action="delete events"))],
)
@audited("event.deleted")
async def delete_event(event_id: UUID, identity: Identity, actor: Caller, database: Database) -> Response:
    """Delete an event; deleting it again changes nothing. Runs whose as-of date came before still use it."""
    await event_service.delete_event(database, identity.tenant, event_id, actor=actor)
    return Response(status_code=204)
