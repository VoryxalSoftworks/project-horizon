"""HTTP routes of the forecasting module: starting a forecast run (#152), the forecast review (#102) and
exports of a completed run (#151).

- The tenant comes only from the verified access token (in the local environment, from the development identity
  of a request without one); another tenant's run or export is not found (404).
- Any role of the tenant reads forecasts, so any role exports and downloads them (08 §3, until the identity
  module's policy engine).
- A run's series and charts are read from its projections in ClickHouse, as the tenant's reader: `409
  run_not_projected` until they are loaded, `503 serving_unavailable` where ClickHouse is not configured.
- Starting a run needs `tenant-admin` or `planning-admin`. The run appears in the run's reads once the worker
  registers it, seconds later; `Idempotency-Key` makes a retried start return the same run.
- The file never passes through the API: the download answers 307 to a link that lasts 60 seconds.
- This router imports nothing from the `ml` dependency group, which the API's image does not have: the API
  imports it directly, not through the module's `api.py`, which does.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date, datetime
from typing import Annotated, Self
from uuid import UUID

from fastapi import Depends, Path, Query
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from horizon.core.auditing import audited
from horizon.core.http.conventions import api_router
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.resources import Database, Lake, ServingStore, Workflows
from horizon.core.http.roles import PLANNING_ADMIN, TENANT_ADMIN, require_any_role, require_roles
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Caller
from horizon.modules.forecasting.application import exports as service
from horizon.modules.forecasting.application import review, run_requests
from horizon.modules.forecasting.domain import review as review_domain
from horizon.modules.forecasting.domain.exports import ExportFormat, ExportKind, ExportRecord
from horizon.modules.forecasting.domain.review import SeriesChart, SeriesKeys
from horizon.modules.forecasting.domain.runs import SCOPE_PATTERN, RunAccuracy, RunRequest, RunStatus
from horizon.modules.forecasting.workflows.export_starter import start_export
from horizon.modules.forecasting.workflows.run_input import request_json
from horizon.modules.forecasting.workflows.starter import start_forecast_run

router = api_router(tags=["forecasting"])


def _starter(workflows: Workflows) -> service.StartExport:
    async def start(context: TenantContext, export_id: UUID) -> None:
        await start_export(workflows.client, workflows.grants, context, export_id)

    return start


Starter = Annotated[service.StartExport, Depends(_starter)]


def _run_starter(workflows: Workflows) -> run_requests.StartRun:
    async def start(context: TenantContext, request: RunRequest, run_id: UUID) -> UUID:
        return await start_forecast_run(workflows.client, workflows.grants, context, request, run_id=run_id)

    return start


RunStarter = Annotated[run_requests.StartRun, Depends(_run_starter)]
_RUN_IDS = uuid.UUID("0b4f6c2e-1f9d-4c3a-9e4b-5a7d2c8e1f60")  # namespace of run ids made from Idempotency-Keys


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


class RunStartRequest(_Model):
    snapshot_id: UUID = Field(description="The committed demand snapshot to forecast from")
    scope: str = Field(default="default", pattern=SCOPE_PATTERN, description="What the run publishes for")
    as_of: date = Field(description="The day the forecast is made at; its first period is the one after the history")
    horizon: int = Field(ge=1, le=260, description="Periods forecast")
    window: int = Field(ge=1, le=3660, description="Periods of history used, the backtest's holdout included")
    backtest: BacktestRequest


class RunStartedOut(_Model):
    id: UUID
    scope: str
    snapshot_id: UUID
    as_of: date
    horizon: int


@router.post(
    "/forecast-runs",
    status_code=202,
    response_model=RunStartedOut,
    dependencies=[Depends(require_roles(TENANT_ADMIN, PLANNING_ADMIN, action="start forecast runs"))],
)
@audited("forecast_run.requested")
async def start_run(
    body: RunStartRequest,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
    starter: RunStarter,
) -> Response:
    """Start a forecast run of a committed snapshot. The run computes in the background: poll
    `GET /v1/forecast-runs/{id}` (404 until the worker registers it, then `running`, then `completed` or
    `failed`)."""
    request = RunRequest(
        scope=body.scope,
        snapshot_id=body.snapshot_id,
        as_of=body.as_of,
        horizon=body.horizon,
        window=body.window,
        backtest_horizon=body.backtest.horizon,
        step=body.backtest.step,
        decision_lag=body.backtest.decision_lag,
        origins=body.backtest.origins,
    )
    tenant = identity.tenant
    # With a key, a retried start (after a rollback, or once the key has expired) starts the same run, not another;
    # the request's digest is in the id, so a key reused for other settings never names the earlier run.
    key = idempotent.workflow_key
    digest = hashlib.sha256(request_json(request).encode()).hexdigest()
    run_id = uuid.uuid5(_RUN_IDS, f"{tenant.tenant_id}:{key}:{digest}") if key is not None else uuid7()
    await run_requests.check_snapshot(database, tenant, request)
    async with database.transaction(tenant) as connection:

        async def create() -> Response:
            await run_requests.request_run(connection, starter, tenant, request, run_id, actor=actor)
            out = RunStartedOut(
                id=run_id,
                scope=request.scope,
                snapshot_id=request.snapshot_id,
                as_of=request.as_of,
                horizon=request.horizon,
            )
            location = {"Location": f"/v1/forecast-runs/{run_id}"}
            return JSONResponse(out.model_dump(mode="json"), status_code=202, headers=location)

        return await idempotent.respond(connection, create)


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


class RunOut(_Model):
    id: UUID
    scope: str
    status: str = Field(description="running, completed, failed or cancelled")
    snapshot_id: UUID
    as_of: date = Field(description="The first forecast period")
    horizon: int
    configuration_sha256: str
    created_at: datetime
    finished_at: datetime | None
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
            as_of=run.as_of,
            horizon=run.horizon,
            configuration_sha256=run.configuration_sha256,
            created_at=run.created_at,
            finished_at=run.finished_at,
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


@router.get("/forecast-runs", dependencies=[Depends(require_any_role(action="read forecast runs"))])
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


@router.get("/forecast-runs/{run_id}", dependencies=[Depends(require_any_role(action="read forecast runs"))])
async def read_run(run_id: UUID, identity: Identity, database: Database) -> RunReviewOut:
    """The run's manifest, when it was published, and its error at the decision lag."""
    found = await review.get_review(database, identity.tenant, run_id)
    out = RunOut.of(found.summary)
    accuracy = None if found.accuracy is None else AccuracyOut.of(found.accuracy)
    return RunReviewOut(**out.model_dump(), accuracy=accuracy, projected=found.projected)


@router.get("/forecast-runs/{run_id}/series", dependencies=[Depends(require_any_role(action="read forecast runs"))])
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
    dependencies=[Depends(require_any_role(action="read forecast runs"))],
)
async def read_series_chart(
    run_id: UUID, series_id: SeriesId, identity: Identity, database: Database, serving: ServingStore
) -> ChartOut:
    """One series: its recorded history, the forecast with its range, and seasonal naive."""
    number = int(series_id)
    if number >= 2**64:
        raise review_domain.SeriesNotFound("the run has no such series")
    return ChartOut.of(await review.chart(database, serving, identity.tenant, run_id, number))
