"""The routes of the planning grid (issues #414 and #418, 09-api-design §4). Keep handlers thin."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from horizon.core.auditing import not_audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import whole_tenant
from horizon.core.http.errors import InvalidCursor, ServingBusy, WorkflowsUnavailable
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import PageParams
from horizon.core.http.permissions import require_permission
from horizon.core.http.rate_limits import cost
from horizon.core.http.resources import Database, ServingStore, WorkflowsIfAny
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.workflows.conventions import TenantWorkflows
from horizon.modules.planning.application.edits import lost_edits
from horizon.modules.planning.application.grid import (
    LEVELS,
    StartLoad,
    TestedPeriods,
    query_grid,
    query_locks,
    query_ranges,
)
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.errors import (
    DemandTypeRequired,
    GridLoadFailed,
    GridNotReady,
    InvalidGridQuery,
    PlanVersionNotFound,
)
from horizon.modules.planning.domain.grid import (
    OUTSIDE,
    Bucket,
    Filter,
    GridPage,
    GridQuery,
    Hierarchy,
    Level,
    LockPage,
    NoRanges,
    RangePage,
)
from horizon.modules.planning.workflows.grid_load_starter import start_grid_load, try_start_edits

LOST_AFTER = timedelta(seconds=30)  # edits that wait longer are asked for again, in case they were lost

router = api_router(tags=["planning"])

Code = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[^\x00]*$")]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LevelIn(_Model):
    hierarchy: Hierarchy
    level: int = Field(ge=1, le=8, description="1: items, locations, customers or channels; then the nodes above")

    def level_of(self) -> Level:
        return Level(self.hierarchy, self.level)


class FilterIn(LevelIn):
    codes: list[Code] = Field(
        min_length=1,
        max_length=200,
        description="Any of them. The codes of all filters together have a limit of about 30,000 characters",
    )


class GridRowsIn(_Model):
    rows: list[LevelIn] = Field(
        min_length=1, max_length=32, description="The levels of the rows, each inside the one before"
    )
    parents: list[Code | None] = Field(
        default=[],
        max_length=31,
        description="The codes of the open rows, one for each of the first levels of `rows`: the answer has the rows "
        "of the next level inside them. null: the row of the series under no node",
    )
    filters: list[FilterIn] = Field(default=[], max_length=32, description="A series passes all of them")
    bucket: Bucket | None = Field(
        default=None,
        description="Sum the forecast's periods into longer ones; without it, its own. A week counts in the month and "
        "the quarter it starts in",
    )
    first: date | None = Field(default=None, description="Only the forecast's periods that start on this day or later")
    last: date | None = Field(default=None, description="Only the forecast's periods that start on this day or before")
    demand_type: DemandType | None = Field(
        default=None,
        description="Which demand the numbers are of. Needed when the plan has several (its `demand_types`): two types "
        "are never added",
    )

    def query(self) -> GridQuery:
        return GridQuery(
            rows=tuple(level.level_of() for level in self.rows),
            parents=tuple(OUTSIDE if code is None else code for code in self.parents),
            filters=tuple(Filter(one.level_of(), tuple(one.codes)) for one in self.filters),
            bucket=self.bucket,
            first=self.first,
            last=self.last,
            demand_type=self.demand_type,
        )


class GridQueryIn(GridRowsIn):
    limit: int = Field(default=100, ge=1, le=200)
    cursor: str | None = Field(default=None, max_length=2048, description="The `next_cursor` of the page before")


class GridRowOut(_Model):
    code: str | None = Field(description="null: the series that are under no node of this level's hierarchy")
    name: str | None = Field(description="null where master data has none")
    series: int = Field(description="How many series the row adds up")
    values: list[float] = Field(description="The `measure`, by period, in the order of `periods`")
    consensus: list[float] = Field(description="The plan's numbers: the same with its edits up to `seq`")


class GridOut(_Model):
    measure: Literal["statistical"] = Field(
        description="What `values` are: the point forecast of the run the plan version is built on"
    )
    demand_type: DemandType | None = Field(description="Of every number; null when the plan's series have none")
    periods: list[date] = Field(description="The first day of each column's period")
    rows: list[GridRowOut] = Field(description="By code, the row without a code last")
    next_cursor: str | None
    seq: int = Field(description="The last of the plan's edits that `consensus` includes. An edit's `base_seq`")
    pending: bool = Field(description="Whether later edits are still being applied: ask again to see them")

    @classmethod
    def of(cls, page: GridPage) -> GridOut:
        rows = [
            GridRowOut(
                code=row.code or None,
                name=row.name,
                series=row.series,
                values=list(row.values),
                consensus=list(row.consensus),
            )
            for row in page.rows
        ]
        return cls(
            measure="statistical",
            demand_type=page.demand_type,
            periods=list(page.periods),
            rows=rows,
            next_cursor=page.next_cursor,
            seq=page.seq,
            pending=page.pending,
        )


class RangeRowOut(_Model):
    code: str | None = Field(description="As in the grid: null for the series that are under no node")
    series: int = Field(description="How many series the row adds up")
    measured_series: int = Field(
        description="Those with an error in the run's backtest. The others, such as new items, add to the forecast "
        "and not to the range: with many of them the range is too narrow. A row of one series has the series' own "
        "range, measured or not"
    )
    low: list[float] | None = Field(description="By period, never below 0; null with too few errors for a range")
    high: list[float] | None = Field(description="By period; null with too few errors for a range")


class GridRangesOut(_Model):
    demand_type: DemandType | None = Field(description="As in the grid")
    unavailable: NoRanges | None = Field(
        description="Why there are no ranges, and no rows: `weeks_only` for months, quarters and days, "
        "and for a run that is not weekly; "
        "`run_without_errors` for a run that did not keep what its backtest missed. The numbers of `grid:query` stand"
    )
    levels: tuple[float, float] = Field(description="The quantiles that `low` and `high` are")
    periods: list[date] = Field(description="As in the grid")
    measured_periods: int = Field(
        description="How many of `periods`, from the first, are as near as those the run's backtest tested. The range "
        "of a later one has the same width and is probably too narrow"
    )
    rows: list[RangeRowOut] = Field(description="The rows that `grid:query` answers to the same request, in its order")
    next_cursor: str | None

    @classmethod
    def of(cls, page: RangePage) -> GridRangesOut:
        return cls(
            demand_type=page.demand_type,
            unavailable=page.unavailable,
            levels=LEVELS,
            periods=list(page.periods),
            measured_periods=page.measured_periods,
            rows=[
                RangeRowOut(
                    code=row.code or None,
                    series=row.series,
                    measured_series=row.measured_series,
                    low=None if row.low is None else list(row.low),
                    high=None if row.high is None else list(row.high),
                )
                for row in page.rows
            ],
            next_cursor=page.next_cursor,
        )


class LockRowOut(_Model):
    code: str | None = Field(description="As in the grid: null for the series that are under no node")
    locked: list[int] = Field(description="By period: how many of the row's series are locked")
    partly: list[int] = Field(
        description="By period: how many others are locked in some of the forecast's own periods that it adds up"
    )


class GridLocksOut(_Model):
    demand_type: DemandType | None = Field(description="As in the grid")
    periods: list[date] = Field(description="As in the grid")
    rows: list[LockRowOut] = Field(
        description="Of the rows that `grid:query` answers to the same request, those with a locked series"
    )
    seq: int = Field(description="The last of the plan's locks and unlocks that this includes")

    @classmethod
    def of(cls, page: LockPage) -> GridLocksOut:
        rows = [
            LockRowOut(code=row.code or None, locked=list(row.locked), partly=list(row.partly)) for row in page.rows
        ]
        return cls(demand_type=page.demand_type, periods=list(page.periods), rows=rows, seq=page.seq)


def starter(workflows: TenantWorkflows | None) -> StartLoad:
    async def start(context: TenantContext, version_id: UUID) -> None:
        await start_grid_load(workflows, context, version_id)

    return start


@router.post(
    "/plan-versions/{plan_version_id}/grid:query",
    dependencies=[
        Depends(require_permission(Permission.DATA_READ)),
        Depends(not_idempotent("a read: it changes nothing")),
        Depends(whole_tenant),
    ],
    openapi_extra=cost(5),
)
@not_audited("a read: it may start the load of the plan version for the grid, which changes no tenant data")
@raises(
    PlanVersionNotFound,
    InvalidGridQuery,
    DemandTypeRequired,
    InvalidCursor,
    GridNotReady,
    GridLoadFailed,
    ServingBusy,
    WorkflowsUnavailable,
)
async def query_plan_grid(
    plan_version_id: UUID,
    body: GridQueryIn,
    identity: Identity,
    database: Database,
    serving: ServingStore,
    workflows: WorkflowsIfAny,
) -> GridOut:
    """The plan version's numbers by the levels asked for, one level of rows at a time. The rows of a level, of all its
    pages, add up to the row they are in. The first query of a plan version may answer `409 grid_not_ready`: ask again
    after `Retry-After`. The numbers are points: a sum of quantiles is not a quantile. `grid:ranges` has the ranges of
    the same rows."""

    page = PageParams(body.limit, body.cursor)
    found = await query_grid(
        database, serving, identity.tenant, plan_version_id, body.query(), page, start_load=starter(workflows)
    )
    if found.pending:
        lost = await lost_edits(database, identity.tenant, plan_version_id, after=LOST_AFTER)
        if lost is not None:
            await try_start_edits(workflows, identity.tenant, plan_version_id, lost)
    return GridOut.of(found)


@router.post(
    "/plan-versions/{plan_version_id}/grid:locks",
    dependencies=[
        Depends(require_permission(Permission.DATA_READ)),
        Depends(not_idempotent("a read: it changes nothing")),
        Depends(whole_tenant),
    ],
    openapi_extra=cost(5),
)
@not_audited("a read: it may start the load of the plan version for the grid, which changes no tenant data")
@raises(
    PlanVersionNotFound,
    InvalidGridQuery,
    DemandTypeRequired,
    InvalidCursor,
    GridNotReady,
    GridLoadFailed,
    ServingBusy,
    WorkflowsUnavailable,
)
async def query_plan_grid_locks(
    plan_version_id: UUID,
    body: GridQueryIn,
    identity: Identity,
    database: Database,
    serving: ServingStore,
    workflows: WorkflowsIfAny,
) -> GridLocksOut:
    """How many series of each cell are locked, for the rows that `grid:query` answers to the same request, its cursor
    included, so the numbers need not wait for it. Compare with the row's `series`: all, some or none."""

    page = PageParams(body.limit, body.cursor)
    found = await query_locks(
        database, serving, identity.tenant, plan_version_id, body.query(), page, start_load=starter(workflows)
    )
    return GridLocksOut.of(found)


def ranges_router(tested_periods: Callable[[], TestedPeriods]) -> APIRouter:
    """The route of the rows' ranges. `tested_periods` is the forecasting module's dependency (`TestedPeriods`)."""
    ranges = api_router(tags=["planning"])

    @ranges.post(
        "/plan-versions/{plan_version_id}/grid:ranges",
        dependencies=[
            Depends(require_permission(Permission.DATA_READ)),
            Depends(not_idempotent("a read: it changes nothing")),
            Depends(whole_tenant),
        ],
        openapi_extra=cost(5),
    )
    @not_audited("a read: it may start the load of the plan version for the grid, which changes no tenant data")
    @raises(
        PlanVersionNotFound,
        InvalidGridQuery,
        DemandTypeRequired,
        InvalidCursor,
        GridNotReady,
        GridLoadFailed,
        ServingBusy,
        WorkflowsUnavailable,
    )
    async def query_plan_grid_ranges(
        plan_version_id: UUID,
        body: GridQueryIn,
        identity: Identity,
        database: Database,
        serving: ServingStore,
        workflows: WorkflowsIfAny,
        tested: TestedPeriods = Depends(tested_periods),  # noqa: B008 - an argument, so not in the annotation
    ) -> GridRangesOut:
        """The 80 % range of the rows that `grid:query` answers to the same request, its cursor included, so the
        numbers need not wait for it. The range of a row comes from what the run's backtest missed for all its series
        together, never from their quantiles: ranges of rows cannot be added. Weeks only."""

        found = await query_ranges(
            database,
            serving,
            identity.tenant,
            plan_version_id,
            body.query(),
            PageParams(body.limit, body.cursor),
            start_load=starter(workflows),
            tested_periods=tested,
        )
        return GridRangesOut.of(found)

    return ranges
