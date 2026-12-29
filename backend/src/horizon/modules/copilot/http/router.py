"""The route of the semantic layer (issue #135, 09-api-design §4). Keep handlers thin."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from horizon.core.auditing import not_audited
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import whole_tenant
from horizon.core.http.errors import Forbidden, ServingBusy
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.rate_limits import cost
from horizon.core.http.resources import Database, ServingStore
from horizon.core.permissions import Permission
from horizon.modules.copilot.application.metrics import Answer, PlanSource, QuerySources, query_metrics
from horizon.modules.copilot.domain.errors import InvalidMetricQuery, MetricQueryTooLarge
from horizon.modules.copilot.domain.model import Bucket, CodeFilter, MetricQuery, SemanticModels, Source, Unit

Name = Annotated[str, StringConstraints(min_length=1, max_length=63)]
Code = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[^\x00]*$")]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MetricFilterIn(_Model):
    dimension: Name
    codes: list[Code] = Field(
        min_length=1,
        max_length=200,
        description="Any of them. The codes of all filters together have a limit of about 30,000 characters",
    )


class MetricQueryIn(_Model):
    version: int = Field(description="Of the semantic model. In a version a name never changes its meaning")
    metrics: list[Name] = Field(
        min_length=1, max_length=5, description="All of one source: forecast, demand, stock or plan"
    )
    dimensions: list[Name] = Field(default=[], max_length=4, description="A row for each of their combinations")
    filters: list[MetricFilterIn] = Field(default=[], max_length=8, description="The numbers pass all of them")
    first: date | None = Field(
        default=None, description="Only the periods that start on this day or later. Demand needs it, and `last`"
    )
    last: date | None = Field(
        default=None, description="Only the periods that start on this day or before; at most five years after `first`"
    )
    bucket: Bucket | None = Field(
        default=None,
        description="Sum the dimension `period` into longer ones; without it, the data's own. A week counts in the "
        "month and the quarter it starts in",
    )
    run_id: UUID | None = Field(
        default=None,
        description="The forecast run that forecast and demand are read of; without it, the published run of the "
        "`default` scope. Demand is the history that the run was made from. Stock and a plan take none",
    )
    plan_version_id: UUID | None = Field(
        default=None,
        description="The plan version that plan metrics are read of, in any state; without it, the one of the "
        "`default` scope that was published last. The others take none",
    )
    order_by: Name | None = Field(
        default=None, description="One of `metrics`, the largest first; without it, by the dimensions"
    )
    limit: int = Field(default=100, ge=1, le=1000)

    def query(self) -> MetricQuery:
        return MetricQuery(
            version=self.version,
            metrics=tuple(self.metrics),
            dimensions=tuple(self.dimensions),
            filters=tuple(CodeFilter(one.dimension, tuple(one.codes)) for one in self.filters),
            first=self.first,
            last=self.last,
            bucket=self.bucket,
            order_by=self.order_by,
            limit=self.limit,
        )


class MetricOut(_Model):
    name: str
    unit: Unit = Field(description="`item_units`: each item in its own unit. `currency`: the tenant's")


class MetricRowOut(_Model):
    dimensions: dict[str, str | None] = Field(
        description="The code or the first day of the period, by dimension. null, for a plan: the series that are "
        "under no node of the level, or have no such code"
    )
    values: dict[str, float | None] = Field(description="By metric; null when the data does not say")


class MetricAnswerOut(_Model):
    version: int
    source: Source
    metrics: list[MetricOut]
    run_id: UUID | None = Field(description="Null for stock")
    snapshot_id: UUID = Field(description="Of the demand history that the run was made from, or of the stock balances")
    balances_on: date | None = Field(description="The day of the stock balances; null for the rest")
    plan_version_id: UUID | None = Field(description="The plan version that was read; null for the rest")
    edits_seq: int | None = Field(
        description="The last of the plan's edits that the numbers include, as `seq` in the grid; null for the rest"
    )
    edits_pending: bool | None = Field(
        description="Whether later edits are still being applied: ask again to see them. null for the rest"
    )
    bucket: Bucket | None = Field(description="The length of the periods; null for stock")
    rows: list[MetricRowOut] = Field(description="None when no row of the data matches")
    truncated: bool = Field(description="Whether `limit` left rows out")

    @classmethod
    def of(cls, answer: Answer) -> MetricAnswerOut:
        return cls(
            version=answer.version,
            source=answer.chosen.source,
            metrics=[MetricOut(name=one.name, unit=one.unit) for one in answer.chosen.metrics],
            run_id=answer.run_id,
            snapshot_id=answer.snapshot_id,
            balances_on=answer.balances_on,
            plan_version_id=None if answer.plan is None else answer.plan.version_id,
            edits_seq=None if answer.plan is None else answer.plan.edits_seq,
            edits_pending=None if answer.plan is None else answer.plan.edits_pending,
            bucket=answer.bucket,
            rows=[MetricRowOut(dimensions=dict(row.dimensions), values=dict(row.values)) for row in answer.rows],
            truncated=answer.truncated,
        )


def _models(request: Request) -> SemanticModels:
    found: SemanticModels = request.app.state.semantic_models  # `create_app` loads them, or fails
    return found


def metrics_router(query_sources: Callable[..., QuerySources], plan_metrics: Callable[..., PlanSource]) -> APIRouter:
    """The route of metric queries. `query_sources` is the forecasting module's dependency (`QuerySources`), and
    `plan_metrics` the planning module's (`PlanSource`)."""
    router = api_router(tags=["copilot"])

    @router.post(
        "/metrics:query",
        dependencies=[
            Depends(require_permission(Permission.DATA_READ)),
            Depends(not_idempotent("a read: it changes nothing")),
            Depends(whole_tenant),
        ],
        openapi_extra=cost(5),
    )
    @not_audited("a read")
    @raises(InvalidMetricQuery, MetricQueryTooLarge, Forbidden, ServingBusy)
    async def query_governed_metrics(
        body: MetricQueryIn,
        identity: Identity,
        database: Database,
        serving: ServingStore,
        models: Annotated[SemanticModels, Depends(_models)],
        sources: QuerySources = Depends(query_sources),  # noqa: B008 - an argument, so not in the annotation
        plans: PlanSource = Depends(plan_metrics),  # noqa: B008 - as above
    ) -> MetricAnswerOut:
        """The metrics of the semantic model (`packages/semantic-model`) by its dimensions, for the caller's tenant.
        Each metric needs its own permission too. The answer names the run, the snapshot, the plan version or the day
        it read. A plan's numbers are those of its grid, and the first query of a plan version may answer
        `409 grid_not_ready`: ask again after `Retry-After`."""
        found = await query_metrics(
            database,
            serving,
            identity.tenant,
            identity.permissions,
            models,
            sources,
            plans,
            body.query(),
            body.run_id,
            body.plan_version_id,
        )
        return MetricAnswerOut.of(found)

    return router
