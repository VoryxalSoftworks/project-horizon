"""HTTP routes of the forecasting module: starting a forecast run (#152), the forecast review (#102), exports of a
completed run (#151) and of a plan version (#314), forecast run schedules (#270, ADR-0020) and
the tenant's events for the calendar features (#98).

- The tenant comes only from the verified access token (in the local environment, from the development identity
  of a request without one); another tenant's run or export is not found (404).
- Any role of the tenant reads forecasts, so any role exports and downloads them (08 §3, until the identity
  module's policy engine).
- A tenant admin or a planning admin saves or deletes a scope's schedule; any role reads them.
- A run's series, charts, inventory policies and inventory health are read from its projections in ClickHouse,
  as the tenant's reader: `409 run_not_projected` until they are loaded, `503 serving_unavailable` where
  ClickHouse is not configured.
- Starting a run needs `tenant-admin` or `planning-admin`. The run appears in the run's reads once the worker
  registers it, seconds later; `Idempotency-Key` makes a retried start return the same run. The same roles cancel one
  that has not ended.
- The file never passes through the API: the download answers 307 to a link that lasts 60 seconds.
- Planning admins and demand planners record and delete events; any role reads them.
- This router imports nothing from the `ml` dependency group, which the API's image does not have: the API
  imports it directly, not through the module's `api.py`, which does.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from horizon.core.auditing import audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.errors import ServingBusy
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database, Lake, RuntimeSettings, ServingStore, Workflows
from horizon.core.ids import uuid7
from horizon.core.permissions import Permission
from horizon.core.recurrence import Every, Recurrence
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Caller
from horizon.modules.forecasting.application import comparison, inventory_health, review, run_requests, schedules
from horizon.modules.forecasting.application import events as event_service
from horizon.modules.forecasting.application import exports as service
from horizon.modules.forecasting.application.run_places import caps_of
from horizon.modules.forecasting.domain.errors import (
    EventNotFound,
    InvalidEvent,
    InvalidRunRequest,
    RunLimitReached,
    TooManyEvents,
    TooManySeries,
    UnknownLocations,
)
from horizon.modules.forecasting.domain.events import MAX_LOCATIONS, MAX_NAME, EventKind, EventRecord
from horizon.modules.forecasting.domain.exports import (
    ExportedPlan,
    ExportExpired,
    ExportFormat,
    ExportNotFound,
    ExportNotReady,
    ExportRecord,
    ExportTooLarge,
    RunExportKind,
)
from horizon.modules.forecasting.domain.inventory_health import (
    Balances,
    HealthFilter,
    HealthGroup,
    HealthGroupKey,
    ItemLocationHealth,
    NoInventoryBalances,
    StockState,
)
from horizon.modules.forecasting.domain.ranges import GroupKey, GroupRange, RunWithoutRanges, UnknownGrouping
from horizon.modules.forecasting.domain.review import RunNotProjected, SeriesChart, SeriesKeys, SeriesNotFound
from horizon.modules.forecasting.domain.run_places import RunCaps, RunPlace
from horizon.modules.forecasting.domain.run_policies import RunPolicy, RunWithoutPolicies
from horizon.modules.forecasting.domain.runs import (
    MODELS,
    SCOPE_PATTERN,
    Pin,
    RunAccuracy,
    RunNotCompleted,
    RunNotFound,
    RunNotRunning,
    RunRequest,
    RunStatus,
)
from horizon.modules.forecasting.domain.schedules import (
    InvalidSchedule,
    RunSchedule,
    ScheduleLimitReached,
    ScheduleNotFound,
)
from horizon.modules.forecasting.workflows.export_starter import start_export
from horizon.modules.forecasting.workflows.run_input import request_json
from horizon.modules.forecasting.workflows.starter import cancel_forecast_run, start_forecast_run
from horizon.modules.ingestion.api import InventorySnapshotNotFound, SnapshotNotFound

router = api_router(tags=["forecasting"])


def _starter(workflows: Workflows) -> service.StartExport:
    async def start(context: TenantContext, export_id: UUID) -> None:
        await start_export(workflows.client, workflows.grants, workflows.runs, context, export_id)

    return start


Starter = Annotated[service.StartExport, Depends(_starter)]


def _run_starter(workflows: Workflows) -> run_requests.StartRun:
    async def start(context: TenantContext, request: RunRequest, place: RunPlace, requested_by: str | None) -> UUID:
        return await start_forecast_run(
            workflows.client,
            workflows.grants,
            workflows.runs,
            context,
            request,
            place,
            requested_by=requested_by,
        )

    return start


def _run_caps(settings: RuntimeSettings) -> RunCaps:
    return caps_of(settings.limits)


def _run_canceller(workflows: Workflows) -> run_requests.CancelRun:
    async def cancel(context: TenantContext, run_id: UUID) -> None:
        await cancel_forecast_run(workflows.client, context, run_id)

    return cancel


RunStarter = Annotated[run_requests.StartRun, Depends(_run_starter)]
RunCanceller = Annotated[run_requests.CancelRun, Depends(_run_canceller)]
Caps = Annotated[RunCaps, Depends(_run_caps)]
_RUN_IDS = uuid.UUID("0b4f6c2e-1f9d-4c3a-9e4b-5a7d2c8e1f60")  # namespace of run ids made from Idempotency-Keys


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExportRequest(_Model):
    kind: RunExportKind = Field(
        description="`forecast`: history used, point forecast and range per series and period; "
        "`holdout`: error and bias by segment and lag range against seasonal naive"
    )
    format: ExportFormat = Field(
        description="`csv`; `xlsx` for up to 1,048,575 rows under the header; `parquet` with typed columns"
    )


class PlanExportRequest(_Model):
    format: ExportFormat = Field(
        description="`csv`; `xlsx` for up to 1,048,575 rows under the header; `parquet` with typed columns"
    )


class ExportOut(_Model):
    id: UUID
    run_id: UUID | None = Field(
        description="The run, or the one that the exported plan is built on; null for a release"
    )
    plan_version_id: UUID | None = Field(description="Of a `plan` export")
    edits_seq: int | None = Field(description="Of a `plan` export: the last of the plan's edits that the file has")
    release_id: UUID | None = Field(description="Of a `release` export: the purchase release")
    kind: str = Field(description="forecast, holdout, plan or release")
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
            plan_version_id=None if export.plan is None else export.plan.version_id,
            edits_seq=None if export.plan is None else export.plan.edits_seq,
            release_id=export.release_id,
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


class BacktestRequest(_Model):
    horizon: int = Field(ge=1, le=260, description="Periods forecast at each origin, and the holdout's length")
    step: int = Field(ge=1, le=260, description="Periods between rolling origins")
    decision_lag: tuple[int, int] = Field(
        description="First and last lead time planners decide at, inside the backtest horizon; they choose the model"
    )
    origins: int = Field(default=4, ge=1, le=52, description="Rolling origins; the holdout is one more")

    @model_validator(mode="after")
    def _lags_inside(self) -> Self:
        first, last = self.decision_lag
        if not 1 <= first <= last <= self.horizon:
            raise ValueError("the decision lag must lie inside the backtest horizon")
        return self


type Code = Annotated[str, Field(min_length=1, max_length=64)]


class PinModel(_Model):
    """A model chosen by hand for the series that have every code given: all the keys of the data's grain name one
    series, fewer name a group, such as an item in every location."""

    model: str = Field(description="The only model of those series", json_schema_extra={"enum": list(MODELS)})
    item_code: Code | None = None
    location_code: Code | None = None
    customer_code: Code | None = None
    channel_code: Code | None = None

    @model_validator(mode="after")
    def _names_series(self) -> Self:
        if self.model not in MODELS:
            raise ValueError("not a model that a run has")
        self.pin()
        return self

    def pin(self) -> Pin:
        return Pin(**self.model_dump())


class RunStartRequest(_Model):
    snapshot_id: UUID = Field(description="The committed demand snapshot to forecast from")
    inventory_snapshot_id: UUID | None = Field(
        default=None,
        description="A committed inventory snapshot, whose balances find stockouts that the demand does not mark. "
        "Without one the run knows only the stockouts the demand marks",
    )
    scope: str = Field(default="default", pattern=SCOPE_PATTERN, description="What the run publishes for")
    as_of: date = Field(description="The day the forecast is made at; its first period is the one after the history")
    horizon: int = Field(ge=1, le=260, description="Periods forecast")
    window: int = Field(ge=1, le=3660, description="Periods of history used, the backtest's holdout included")
    backtest: BacktestRequest
    pins: list[PinModel] | None = Field(
        default=None,
        max_length=1000,
        description="Models chosen by hand. The pin with the most codes wins, then the first. Without this field the "
        "run has the pins of its scope's published run; an empty list removes them. A code "
        "that no series has pins nothing. A pretrained model cannot be pinned in a run of more than 64 periods, and "
        "such a run leaves it out of the published run's pins",
    )


class RunStartedOut(_Model):
    id: UUID
    scope: str
    snapshot_id: UUID
    inventory_snapshot_id: UUID | None = Field(description="Null for a run without one")
    as_of: date
    horizon: int


@router.post(
    "/forecast-runs",
    status_code=202,
    response_model=RunStartedOut,
    dependencies=[Depends(require_permission(Permission.FORECAST_RUNS_START))],
)
@audited("forecast_run.requested")
@raises(SnapshotNotFound, InventorySnapshotNotFound, InvalidRunRequest, TooManySeries, RunLimitReached)
async def start_run(
    body: RunStartRequest,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
    starter: RunStarter,
    caps: Caps,
) -> Response:
    """Start a forecast run of a committed snapshot. The run computes in the background: poll
    `GET /v1/forecast-runs/{id}` (404 until the worker registers it, then `running`, then `completed` or
    `failed`, with its `error_code`). A request that can never make a run of its data is refused, and so is one for
    more series than a run may have, or while the tenant has as many unfinished runs as it may."""
    request = RunRequest(
        scope=body.scope,
        snapshot_id=body.snapshot_id,
        inventory_snapshot_id=body.inventory_snapshot_id,
        as_of=body.as_of,
        horizon=body.horizon,
        window=body.window,
        backtest_horizon=body.backtest.horizon,
        step=body.backtest.step,
        decision_lag=body.backtest.decision_lag,
        origins=body.backtest.origins,
        pins=None if body.pins is None else tuple(pin.pin() for pin in body.pins),
    )
    tenant = identity.tenant
    # With a key, a retried start (after a rollback, or once the key has expired) starts the same run, not another;
    # the request's digest is in the id, so a key reused for other settings never names the earlier run.
    key = idempotent.workflow_key
    digest = hashlib.sha256(request_json(request).encode()).hexdigest()
    run_id = uuid.uuid5(_RUN_IDS, f"{tenant.tenant_id}:{key}:{digest}") if key is not None else uuid7()
    snapshot = await run_requests.check_snapshot(database, tenant, request)
    resolved = await comparison.with_previous_run(database, tenant, request, run_id)
    async with database.transaction(tenant) as connection:

        async def create() -> Response:
            await run_requests.request_run(connection, starter, tenant, resolved, run_id, snapshot, caps, actor=actor)
            out = RunStartedOut(
                id=run_id,
                scope=request.scope,
                snapshot_id=request.snapshot_id,
                inventory_snapshot_id=request.inventory_snapshot_id,
                as_of=request.as_of,
                horizon=request.horizon,
            )
            location = {"Location": f"/v1/forecast-runs/{run_id}"}
            return JSONResponse(out.model_dump(mode="json"), status_code=202, headers=location)

        return await idempotent.respond(connection, create)


class RunCancelOut(_Model):
    id: UUID


@router.post(
    "/forecast-runs/{run_id}:cancel",
    status_code=202,
    dependencies=[
        Depends(require_permission(Permission.FORECAST_RUNS_START)),
        Depends(not_idempotent("safe to repeat: a run that was asked to stop is asked again")),
    ],
)
@audited("forecast_run.cancel_requested")
@raises(RunNotFound, RunNotRunning)
async def cancel_run(
    run_id: UUID, identity: Identity, actor: Caller, database: Database, cancel: RunCanceller, response: Response
) -> RunCancelOut:
    """Ask a forecast run to stop, also one that `GET /v1/forecast-runs/{id}` does not show yet. The answer means asked,
    not done: the run is `cancelled` a moment later, and the tenant may start another from then on. A run that completes
    before the request reaches it stays `completed` and is published. One that no worker had registered never
    appears."""
    async with database.transaction(identity.tenant) as connection:
        await run_requests.cancel_run(connection, cancel, identity.tenant, run_id, actor=actor)
    response.headers["Location"] = f"/v1/forecast-runs/{run_id}"
    return RunCancelOut(id=run_id)


@router.post(
    "/forecast-runs/{run_id}/exports",
    status_code=202,
    response_model=ExportOut,
    dependencies=[
        Depends(require_permission(Permission.DATA_READ)),
        Depends(not_idempotent("safe to repeat: asking again returns the run's export of that kind and format")),
    ],
)
@audited("export.requested")
@raises(RunNotFound, RunNotCompleted, ExportTooLarge)
async def request_export(
    run_id: UUID, body: ExportRequest, identity: Identity, actor: Caller, database: Database, starter: Starter
) -> JSONResponse:
    """Make a file of a completed run in the background. Poll the export, then download it."""
    export = await service.request_export(
        database, starter, identity.tenant, run_id, body.kind, body.format, actor=actor
    )
    return _accepted(export)


def _accepted(export: ExportRecord) -> JSONResponse:
    out = ExportOut.of(export).model_dump(mode="json")
    return JSONResponse(out, status_code=202, headers={"Location": f"/v1/exports/{export.id}"})


# The run that a plan version is built on, and the `seq` of its last edit.
FindPlan = Callable[[TenantContext, UUID], Awaitable[tuple[UUID, int]]]


def plan_exports_router(exported_plan: Callable[..., FindPlan]) -> APIRouter:
    """The route that exports a plan version. `exported_plan` is the planning module's dependency, which finds it."""
    plans = api_router(tags=["planning"])

    @plans.post(
        "/plan-versions/{plan_version_id}/exports",
        status_code=202,
        response_model=ExportOut,
        dependencies=[
            Depends(require_permission(Permission.DATA_READ)),
            Depends(not_idempotent("safe to repeat: asking again returns the export of the same edits and format")),
        ],
    )
    @audited("export.requested")
    @raises(ExportTooLarge)
    async def request_plan_export(
        plan_version_id: UUID,
        body: PlanExportRequest,
        identity: Identity,
        actor: Caller,
        database: Database,
        starter: Starter,
        find_plan: FindPlan = Depends(exported_plan),  # noqa: B008 - an argument, so not in the annotation
    ) -> JSONResponse:
        """Make a file of a plan version in the background: every series and period, with the run's forecast and the
        plan's number, which has the edits applied by now. Poll the export, then download it."""
        run_id, edits_seq = await find_plan(identity.tenant, plan_version_id)
        plan = ExportedPlan(plan_version_id, edits_seq)
        export = await service.request_plan_export(
            database, starter, identity.tenant, run_id, plan, body.format, actor=actor
        )
        return _accepted(export)

    return plans


FindRelease = Callable[[TenantContext, UUID], Awaitable[None]]


def release_exports_router(
    exported_release: Callable[..., FindRelease], exported_transfer_release: Callable[..., FindRelease]
) -> APIRouter:
    """The routes that export a release of purchases or of transfers. The arguments are the inventory module's
    dependencies, which find it."""
    releases = api_router(tags=["inventory"])
    options: dict[str, Any] = {
        "status_code": 202,
        "response_model": ExportOut,
        "dependencies": [
            Depends(require_permission(Permission.DATA_READ)),
            Depends(not_idempotent("safe to repeat: asking again returns the release's export of that format")),
        ],
    }

    @releases.post("/purchase-releases/{release_id}/exports", **options)
    @audited("export.requested")
    @raises(ExportTooLarge)
    async def request_release_export(
        release_id: UUID,
        body: PlanExportRequest,
        identity: Identity,
        actor: Caller,
        database: Database,
        starter: Starter,
        find_release: FindRelease = Depends(exported_release),  # noqa: B008 - an argument, so not in the annotation
    ) -> JSONResponse:
        """Make a file of a release in the background, for the ERP to import: every purchase with its item, location,
        quantity, order date and expected receipt. Its lines never change, so a file made again has the same ones."""
        await find_release(identity.tenant, release_id)
        export = await service.request_release_export(
            database, starter, identity.tenant, release_id, body.format, actor=actor
        )
        return _accepted(export)

    @releases.post("/transfer-releases/{release_id}/exports", **options)
    @audited("export.requested")
    @raises(ExportTooLarge)
    async def request_transfer_release_export(
        release_id: UUID,
        body: PlanExportRequest,
        identity: Identity,
        actor: Caller,
        database: Database,
        starter: Starter,
        find_release: FindRelease = Depends(exported_transfer_release),  # noqa: B008 - as above
    ) -> JSONResponse:
        """The same for a release of transfers, whose lines also have the location that each leaves."""
        await find_release(identity.tenant, release_id)
        export = await service.request_release_export(
            database, starter, identity.tenant, release_id, body.format, actor=actor
        )
        return _accepted(export)

    return releases


@router.get("/exports/{export_id}", dependencies=[Depends(require_permission(Permission.DATA_READ))])
@raises(ExportNotFound)
async def read_export(export_id: UUID, identity: Identity, database: Database) -> ExportOut:
    return ExportOut.of(await service.get_export(database, identity.tenant, export_id))


@router.get(
    "/exports/{export_id}/download",
    status_code=307,
    response_class=RedirectResponse,
    dependencies=[Depends(require_permission(Permission.DATA_READ))],
)
@raises(ExportNotFound, ExportExpired, ExportNotReady)
async def download_export(
    export_id: UUID, identity: Identity, actor: Caller, database: Database, lake: Lake
) -> RedirectResponse:
    """A redirect to the file, by a link that lasts 60 seconds. Each download is audited."""
    link = await service.download_export(database, lake, identity.tenant, export_id, actor=actor)
    return RedirectResponse(link.url, status_code=307, headers={"Cache-Control": "no-store"})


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
    dependencies=[Depends(require_permission(Permission.FORECAST_SCHEDULES_MANAGE))],
)
@audited("forecast_schedule.saved")
@raises(InvalidSchedule, ScheduleLimitReached)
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


@router.get("/forecast-schedules", dependencies=[Depends(require_permission(Permission.DATA_READ))])
@raises()
async def list_schedules(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[ScheduleOut]:
    found, cursor = await schedules.list_schedules(database, identity.tenant, page)
    return CursorPage(items=[ScheduleOut.of(schedule) for schedule in found], next_cursor=cursor)


@router.delete(
    "/forecast-schedules/{scope}",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(require_permission(Permission.FORECAST_SCHEDULES_MANAGE))],
)
@audited("forecast_schedule.deleted")
@raises(ScheduleNotFound)
async def delete_schedule(scope: ScopePath, identity: Identity, actor: Caller, database: Database) -> Response:
    """Stop the scope's schedule; runs it started go on."""
    await schedules.delete_schedule(database, identity.tenant, scope, actor=actor)
    return Response(status_code=204)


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
    dependencies=[Depends(require_permission(Permission.EVENTS_MANAGE))],
)
@audited("event.recorded")
@raises(InvalidEvent, UnknownLocations, TooManyEvents)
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


@router.get("/events", dependencies=[Depends(require_permission(Permission.DATA_READ))])
@raises()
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


@router.get("/events/{event_id}", dependencies=[Depends(require_permission(Permission.DATA_READ))])
@raises(EventNotFound)
async def read_event(event_id: UUID, identity: Identity, database: Database) -> EventOut:
    return EventOut.of(await event_service.get_event(database, identity.tenant, event_id))


@router.delete(
    "/events/{event_id}",
    status_code=204,
    response_class=Response,
    dependencies=[Depends(require_permission(Permission.EVENTS_MANAGE))],
)
@audited("event.deleted")
@raises(EventNotFound)
async def delete_event(event_id: UUID, identity: Identity, actor: Caller, database: Database) -> Response:
    """Delete an event; deleting it again changes nothing. Runs whose as-of date came before still use it."""
    await event_service.delete_event(database, identity.tenant, event_id, actor=actor)
    return Response(status_code=204)


# ---- the forecast review (#102) ------------------------------------------------------------------------------ #

SeriesId = Annotated[str, Path(pattern=r"^[0-9]{1,20}$", description="A series of the run, as `GET …/series` names it")]


class AccuracyOut(_Model):
    lag_first: int = Field(description="The decision lag range, in periods after the as-of date")
    lag_last: int
    series: int
    wape: float | None = Field(description="Weighted absolute percentage error, as a fraction of the demand")
    bias: float | None = Field(description="Forecast minus actual, as a fraction of the demand")
    seasonal_naive_wape: float | None
    seasonal_naive_bias: float | None

    @classmethod
    def of(cls, accuracy: RunAccuracy) -> AccuracyOut:
        return cls(
            lag_first=accuracy.lag_first,
            lag_last=accuracy.lag_last,
            series=accuracy.series,
            wape=accuracy.wape,
            bias=accuracy.bias,
            seasonal_naive_wape=accuracy.seasonal_naive_wape,
            seasonal_naive_bias=accuracy.seasonal_naive_bias,
        )


class PinOut(_Model):
    model: str
    item_code: str | None = Field(description="Null when the pin is for every item, as for the other codes")
    location_code: str | None
    customer_code: str | None
    channel_code: str | None

    @classmethod
    def of(cls, pin: Pin) -> PinOut:
        return cls(
            model=pin.model,
            item_code=pin.item_code,
            location_code=pin.location_code,
            customer_code=pin.customer_code,
            channel_code=pin.channel_code,
        )


class RunOut(_Model):
    id: UUID
    scope: str
    status: str = Field(description="running, completed, failed or cancelled")
    snapshot_id: UUID
    inventory_snapshot_id: UUID | None = Field(description="Null for a run without one")
    as_of: date = Field(description="The first forecast period")
    horizon: int
    configuration_sha256: str
    compared_run_id: UUID | None = Field(
        description="The run whose models each series keeps unless the new ones are better by a margin; null for none"
    )
    pins: list[PinOut] = Field(
        description="The models chosen by hand; the one with the most codes wins, then the first"
    )
    created_at: datetime
    finished_at: datetime | None
    error_code: str | None = Field(
        description="Why it failed: `history_too_short`, `too_many_series`, `run_timed_out`, `run_lost` (it stopped "
        "before its end and nobody marked it), `run_inputs_changed`, `run_outputs_invalid`, "
        "`model_weights_unavailable`, or `run_failed` for anything else. Null for a run that did not fail, or failed "
        "before reasons were kept"
    )
    published_at: datetime | None = Field(
        description="When it first became its scope's published run; kept when a newer run supersedes it"
    )

    @classmethod
    def of(cls, summary: review.RunSummary) -> RunOut:
        run = summary.run
        return cls(
            id=run.id,
            scope=run.scope,
            status=run.status.value,
            snapshot_id=run.snapshot_id,
            inventory_snapshot_id=run.inventory_snapshot_id,
            as_of=run.as_of,
            horizon=run.horizon,
            configuration_sha256=run.configuration_sha256,
            compared_run_id=run.compared_run_id,
            pins=[PinOut.of(pin) for pin in run.pins],
            created_at=run.created_at,
            finished_at=run.finished_at,
            error_code=run.error_code,
            published_at=summary.published_at,
        )


class RunReviewOut(RunOut):
    accuracy: AccuracyOut | None = Field(description="Holdout error at the decision lag; null until completed")
    projected: bool = Field(description="Whether its series can be read")


class RunSeriesOut(_Model):
    series_id: str = Field(description="An opaque id: a 64-bit number, so a string")
    item_code: str
    location_code: str
    customer_code: str
    channel_code: str
    demand_type: str

    @classmethod
    def of(cls, keys: SeriesKeys) -> RunSeriesOut:
        return cls(
            series_id=str(keys.series_id),
            item_code=keys.item_code,
            location_code=keys.location_code,
            customer_code=keys.customer_code,
            channel_code=keys.channel_code,
            demand_type=keys.demand_type,
        )


class PeriodValue(_Model):
    period_start: date
    value: float | None = Field(description="Null where the period is unknown")


class QuantileOut(_Model):
    level: float
    value: float


class ForecastPointOut(_Model):
    period_start: date
    lag: int
    model: str
    forecast: float
    quantiles: list[QuantileOut] = Field(description="Lowest level first")


class ChartOut(_Model):
    series: RunSeriesOut
    history: list[PeriodValue] = Field(description="Recorded demand before the as-of date, every period")
    forecast: list[ForecastPointOut]
    seasonal_naive: list[PeriodValue] = Field(description="The benchmark over the forecast's periods")

    @classmethod
    def of(cls, chart: SeriesChart) -> ChartOut:
        return cls(
            series=RunSeriesOut.of(chart.keys),
            history=[PeriodValue(period_start=day, value=value) for day, value in chart.history],
            forecast=[
                ForecastPointOut(
                    period_start=point.period_start,
                    lag=point.lag,
                    model=point.model,
                    forecast=point.forecast,
                    quantiles=[QuantileOut(level=level, value=value) for level, value in point.quantiles],
                )
                for point in chart.forecast
            ],
            seasonal_naive=[PeriodValue(period_start=day, value=value) for day, value in chart.seasonal_naive],
        )


class GroupPeriodOut(_Model):
    period_start: date
    forecast: float = Field(description="The sum of the series' forecasts")
    quantiles: list[QuantileOut] = Field(
        description="Lowest level first. Empty when the run's backtest is too short to give a range"
    )


class GroupRangeOut(_Model):
    code: str = Field(description="The code the series share; empty for the total")
    demand_type: str = Field(description="Empty when the run's series have none. Two types are never added")
    series: int = Field(description="How many series are in the group")
    periods: list[GroupPeriodOut]

    @classmethod
    def of(cls, group: GroupRange) -> GroupRangeOut:
        return cls(
            code=group.code,
            demand_type=group.demand_type,
            series=group.series,
            periods=[
                GroupPeriodOut(
                    period_start=period.period_start,
                    forecast=period.forecast,
                    quantiles=[QuantileOut(level=level, value=value) for level, value in period.quantiles],
                )
                for period in group.periods
            ],
        )


class RunPolicyOut(_Model):
    """An item-location's levels in this run, with every number they came from. A `*_basis` says where the value was
    set; more of them may be added."""

    item_code: str
    location_code: str | None = Field(description="Null when the demand has no locations")
    demand_type: str | None = Field(description="The one the levels were made from; null when the demand has none")
    segment: str = Field(description="`AX` to `CZ`: value share, then how steady the demand is")
    demand_class: str | None = Field(
        description="Of the series with most of the demand, such as `smooth` or `intermittent`; null without one"
    )
    service_level: float = Field(description="Cycle service level, 0 to 1")
    service_level_basis: str = Field(description="`segment`, or `item_location` when it has its own")
    lead_time_days: float | None = Field(description="Null when none was set: then there are no levels")
    lead_time_basis: str | None = Field(
        description="`item_location`, `master_data` or `default`; null without a lead time"
    )
    lead_time_deviation_days: float = Field(description="Standard deviation of the lead time")
    lead_time_deviation_basis: str = Field(
        description="`item_location`, `master_data`, `default`, or `constant`: none was set, so it is 0"
    )
    review_days: float = Field(description="Days between orders")
    review_basis: str = Field(
        description="`item_location`, `master_data`, `default`, or `standard`: none was set, so it is weekly"
    )
    expected_demand: float | None = Field(description="Over the lead time and the review period")
    lead_time_demand: float | None = Field(description="Expected over the lead time")
    deviation: float | None = Field(
        description="Standard deviation of the demand over the lead time and the review period"
    )
    period_correlation: float = Field(description="Between periods, of the errors of the run's backtest")
    period_correlation_basis: str = Field(
        description="What it was measured on: `demand_class`, `all` series, or `none`, for periods taken as independent"
    )
    series_correlation: float = Field(description="Between the series of an item-location, of the same errors")
    series_correlation_basis: str = Field(description="As `period_correlation_basis`")
    method: str | None = Field(
        description="How demand over the interval was made: `gamma` or `simulation`; null without levels"
    )
    order_up_to: float | None = Field(description="The level an order brings the stock position to")
    safety_stock: float | None = Field(description="`order_up_to` less `expected_demand`")
    reorder_point: float | None = Field(description="`lead_time_demand` plus `safety_stock`")
    uncomputed: str | None = Field(
        description="Why there are no levels, such as `no_lead_time`, `horizon_too_short` or `no_forecast`"
    )

    @classmethod
    def of(cls, policy: RunPolicy) -> RunPolicyOut:
        return cls(**dataclasses.asdict(policy))


class StockBalancesOut(_Model):
    """The stock balances a run's levels are compared with: the last day of an inventory snapshot."""

    inventory_snapshot_id: UUID
    day: date = Field(description="The day of the balances")
    bucket: Literal["day", "week", "month"] = Field(description="How often the tenant sends them")
    created_at: datetime = Field(description="When they were committed")
    old: bool = Field(description="The next ones are late: one period and 7 days went by since their day")

    @classmethod
    def of(cls, balances: Balances) -> StockBalancesOut:
        return cls(
            inventory_snapshot_id=balances.snapshot_id,
            day=balances.day,
            bucket=balances.bucket,
            created_at=balances.created_at,
            old=balances.old(datetime.now(UTC).date()),
        )


class HealthCountsOut(_Model):
    item_locations: int = Field(description="The sum of the states below")
    out_of_stock: int = Field(description="Nothing available, and demand is expected")
    at_risk: int = Field(description="The stock position is below the reorder point")
    excess: int = Field(description="The stock position is above the order-up-to level")
    healthy: int
    no_balance: int = Field(description="The balances do not have them. Some systems leave out items without stock")
    no_levels: int = Field(description="The run has no levels for them")
    median_coverage_days: float | None = Field(
        description="Of the ones with a balance, a lead time and expected demand; null when there are none"
    )

    @classmethod
    def values(cls, group: HealthGroup) -> dict[str, Any]:
        counts = {state.value: count for state, count in group.states.items()}
        return counts | {
            "item_locations": group.item_locations,
            "median_coverage_days": group.median_coverage_days,
        }


class HealthGroupOut(HealthCountsOut):
    code: str | None = Field(
        description="The segment (`AX` to `CZ`) or the location. Null for item-locations with stock that the run does "
        "not have, which have no segment"
    )


class InventoryHealthOut(_Model):
    balances: StockBalancesOut
    total: HealthCountsOut
    items: list[HealthGroupOut] = Field(description="The groups with the most out of stock or at risk first")
    next_cursor: str | None = Field(description="Null on the last page")


class ItemLocationHealthOut(_Model):
    """An item-location's stock next to its levels in the run. Quantities are in the item's unit."""

    item_code: str
    location_code: str | None = Field(description="Null when the run has no locations: the stock of all is added up")
    demand_type: str | None = Field(description="The one the levels were made from; null when the demand has none")
    segment: str | None = Field(description="`AX` to `CZ`; null when the run does not have the item-location")
    state: StockState
    on_hand: float | None = Field(description="Null without a balance")
    in_transit: float | None = Field(description="Null when the balances do not say, which counts as 0")
    on_order: float | None = Field(description="Ordered from suppliers and not in transit yet; as `in_transit`")
    allocated: float | None = Field(description="Reserved for orders; as `in_transit`")
    blocked: float | None = Field(description="Held, for example by quality; as `in_transit`")
    available: float | None = Field(description="`on_hand` less `allocated` and `blocked`")
    position: float | None = Field(description="`available` plus `in_transit` and `on_order`")
    daily_demand: float | None = Field(
        description="Expected over the lead time and the review period, by day; null without a lead time"
    )
    coverage_days: float | None = Field(description="`available` over `daily_demand`; null without expected demand")
    lead_time_days: float | None
    review_days: float | None
    reorder_point: float | None
    order_up_to: float | None
    gap: float | None = Field(
        description="Out of stock or at risk: what the position lacks to the reorder point. In excess: what it has "
        "over the order-up-to level. Null otherwise"
    )
    gap_days: float | None = Field(description="`gap` in days of demand; null without expected demand")
    uncomputed: str | None = Field(
        description="Why there are no levels, such as `no_lead_time`, `horizon_too_short`, `no_forecast`, or "
        "`not_in_run`: it has stock and the run does not have it"
    )

    @classmethod
    def of(cls, one: ItemLocationHealth) -> ItemLocationHealthOut:
        return cls(**dataclasses.asdict(one))


class InventoryHealthItemsOut(_Model):
    balances: StockBalancesOut
    items: list[ItemLocationHealthOut]
    next_cursor: str | None = Field(description="Null on the last page")


@router.get("/forecast-runs", dependencies=[Depends(require_permission(Permission.DATA_READ))])
@raises()
async def list_runs(
    identity: Identity,
    database: Database,
    page: Annotated[PageParams, Depends(page_params)],
    scope: Annotated[str | None, Query(pattern=SCOPE_PATTERN)] = None,
    status: RunStatus | None = None,
) -> CursorPage[RunOut]:
    """The tenant's forecast runs, newest first."""
    found, cursor = await review.list_runs(database, identity.tenant, page, scope=scope, status=status)
    return CursorPage(items=[RunOut.of(summary) for summary in found], next_cursor=cursor)


@router.get("/forecast-runs/{run_id}", dependencies=[Depends(require_permission(Permission.DATA_READ))])
@raises(RunNotFound)
async def read_run(run_id: UUID, identity: Identity, database: Database) -> RunReviewOut:
    """The run's manifest, when it was published, and its error at the decision lag."""
    found = await review.get_review(database, identity.tenant, run_id)
    out = RunOut.of(found.summary)
    accuracy = None if found.accuracy is None else AccuracyOut.of(found.accuracy)
    return RunReviewOut(**out.model_dump(), accuracy=accuracy, projected=found.projected)


@router.get("/forecast-runs/{run_id}/series", dependencies=[Depends(require_permission(Permission.DATA_READ))])
@raises(RunNotFound, RunNotProjected, ServingBusy)
async def list_run_series(
    run_id: UUID,
    identity: Identity,
    database: Database,
    serving: ServingStore,
    page: Annotated[PageParams, Depends(page_params)],
    search: Annotated[str | None, Query(min_length=1, max_length=review.MAX_SEARCH)] = None,
) -> CursorPage[RunSeriesOut]:
    """The run's series, those whose item, location, customer or channel code contains `search` (case ignored)."""
    found, cursor = await review.list_series(database, serving, identity.tenant, run_id, page, search)
    return CursorPage(items=[RunSeriesOut.of(keys) for keys in found], next_cursor=cursor)


@router.get(
    "/forecast-runs/{run_id}/series/{series_id}",
    dependencies=[Depends(require_permission(Permission.DATA_READ))],
)
@raises(RunNotFound, RunNotProjected, SeriesNotFound, ServingBusy)
async def read_series_chart(
    run_id: UUID, series_id: SeriesId, identity: Identity, database: Database, serving: ServingStore
) -> ChartOut:
    """One series: its recorded history, the forecast with its range, and seasonal naive."""
    number = int(series_id)
    if number >= 2**64:
        raise SeriesNotFound("the run has no such series")
    return ChartOut.of(await review.chart(database, serving, identity.tenant, run_id, number))


@router.get("/forecast-runs/{run_id}/ranges", dependencies=[Depends(require_permission(Permission.DATA_READ))])
@raises(RunNotFound, RunNotProjected, RunWithoutRanges, UnknownGrouping, ServingBusy)
async def list_run_ranges(
    run_id: UUID,
    identity: Identity,
    database: Database,
    serving: ServingStore,
    page: Annotated[PageParams, Depends(page_params)],
    by: Annotated[GroupKey, Query(description="What the series of a group share")] = GroupKey.TOTAL,
) -> CursorPage[GroupRangeOut]:
    """The run's forecast and its range for groups of series: all of them, or those of each item, location, customer
    or channel. The range of a group is not the sum of its series' ranges, and ranges of groups cannot be added."""
    found, cursor = await review.list_ranges(database, serving, identity.tenant, run_id, by, page)
    return CursorPage(items=[GroupRangeOut.of(group) for group in found], next_cursor=cursor)


@router.get(
    "/forecast-runs/{run_id}/inventory-policies", dependencies=[Depends(require_permission(Permission.DATA_READ))]
)
@raises(RunNotFound, RunNotProjected, RunWithoutPolicies, ServingBusy)
async def list_run_policies(
    run_id: UUID,
    identity: Identity,
    database: Database,
    serving: ServingStore,
    page: Annotated[PageParams, Depends(page_params)],
    item_code: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
) -> CursorPage[RunPolicyOut]:
    """The safety stock, reorder point and order-up-to level of each item-location of the run, by item and location,
    with the numbers that explain them."""
    found, cursor = await review.list_policies(database, serving, identity.tenant, run_id, page, item_code)
    return CursorPage(items=[RunPolicyOut.of(policy) for policy in found], next_cursor=cursor)


SegmentQuery = Annotated[str | None, Query(pattern="^[ABC][XYZ]$", description="Only this segment, such as `AX`")]
CodeQuery = Annotated[str | None, Query(min_length=1, max_length=256, description="Only this code (exact)")]


@router.get(
    "/forecast-runs/{run_id}/inventory-health", dependencies=[Depends(require_permission(Permission.DATA_READ))]
)
@raises(RunNotFound, RunNotProjected, RunWithoutPolicies, NoInventoryBalances, UnknownGrouping, ServingBusy)
async def read_inventory_health(
    run_id: UUID,
    identity: Identity,
    database: Database,
    serving: ServingStore,
    page: Annotated[PageParams, Depends(page_params)],
    by: Annotated[
        HealthGroupKey, Query(description="What the item-locations of a group share")
    ] = HealthGroupKey.SEGMENT,
    segment: SegmentQuery = None,
    location_code: CodeQuery = None,
) -> InventoryHealthOut:
    """How many item-locations are out of stock, at risk, in excess or healthy, and their median coverage, by segment
    or by location: the run's levels next to the newest stock balances."""
    only = HealthFilter(segment=segment, location_code=location_code)
    balances, total, groups, cursor = await inventory_health.read_groups(
        database, serving, identity.tenant, run_id, by, only, page
    )
    return InventoryHealthOut(
        balances=StockBalancesOut.of(balances),
        total=HealthCountsOut(**HealthCountsOut.values(total)),
        items=[HealthGroupOut(code=group.code, **HealthGroupOut.values(group)) for group in groups],
        next_cursor=cursor,
    )


@router.get(
    "/forecast-runs/{run_id}/inventory-health/item-locations",
    dependencies=[Depends(require_permission(Permission.DATA_READ))],
)
@raises(RunNotFound, RunNotProjected, RunWithoutPolicies, NoInventoryBalances, UnknownGrouping, ServingBusy)
async def list_inventory_health(
    run_id: UUID,
    identity: Identity,
    database: Database,
    serving: ServingStore,
    page: Annotated[PageParams, Depends(page_params)],
    state: StockState | None = None,
    segment: SegmentQuery = None,
    location_code: CodeQuery = None,
    item_code: CodeQuery = None,
) -> InventoryHealthItemsOut:
    """Each item-location's stock next to its levels in the run: by state, out of stock first, then the ones that lack
    the most days of demand, or have the most too many. All pages of a list are of the same balances."""
    only = HealthFilter(segment=segment, location_code=location_code, item_code=item_code, state=state)
    balances, found, cursor = await inventory_health.list_item_locations(
        database, serving, identity.tenant, run_id, only, page
    )
    return InventoryHealthItemsOut(
        balances=StockBalancesOut.of(balances),
        items=[ItemLocationHealthOut.of(one) for one in found],
        next_cursor=cursor,
    )
