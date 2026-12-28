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
from horizon.core.http.errors import Forbidden, ServingBusy
from horizon.core.http.idempotency import not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.rate_limits import cost
from horizon.core.http.resources import Database, ServingStore
from horizon.core.permissions import Permission
from horizon.modules.copilot.application.metrics import Answer, QuerySources, query_metrics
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
    metrics: list[Name] = Field(min_length=1, max_length=5, description="All of one source: forecast, demand or stock")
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
        "`default` scope. Demand is the history that the run was made from. Stock takes none",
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
    dimensions: dict[str, str] = Field(description="The code or the first day of the period, by dimension")
    values: dict[str, float | None] = Field(description="By metric; null when the data does not say")


class MetricAnswerOut(_Model):
    version: int
    source: Source
    metrics: list[MetricOut]
    run_id: UUID | None = Field(description="Null for stock")
    snapshot_id: UUID = Field(description="Of the demand history that the run was made from, or of the stock balances")
    balances_on: date | None = Field(description="The day of the stock balances; null for the rest")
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
            bucket=answer.bucket,
            rows=[MetricRowOut(dimensions=dict(row.dimensions), values=dict(row.values)) for row in answer.rows],
            truncated=answer.truncated,
        )


def _models(request: Request) -> SemanticModels:
    found: SemanticModels = request.app.state.semantic_models  # `create_app` loads them, or fails
    return found


def metrics_router(query_sources: Callable[..., QuerySources]) -> APIRouter:
    """The route of metric queries. `query_sources` is the forecasting module's dependency (`QuerySources`)."""
    router = api_router(tags=["copilot"])

    @router.post(
        "/metrics:query",
        dependencies=[
            Depends(require_permission(Permission.DATA_READ)),
            Depends(not_idempotent("a read: it changes nothing")),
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
    ) -> MetricAnswerOut:
        """The metrics of the semantic model (`packages/semantic-model`) by its dimensions, for the caller's tenant.
        Each metric needs its own permission too. The answer names the run, the snapshot or the day it read."""
        found = await query_metrics(
            database, serving, identity.tenant, identity.permissions, models, sources, body.query(), body.run_id
        )
        return MetricAnswerOut.of(found)

    return router
