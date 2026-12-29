"""The route of a plan's forecast value added (issue #32, 05-planning-engine §6, 09-api-design §4). Keep handlers thin.

Any role reads what the plan as a whole did. What one person's edits did is about their work: who may publish plans sees
it of everybody, and anybody else only their own. An API key gets no adjusters."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import whole_tenant
from horizon.core.http.identity import Identity
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.planning.application import fva as service
from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.errors import DemandTypeRequired, InvalidGridQuery, PlanVersionNotFound
from horizon.modules.planning.domain.fva import Awaits, LevelResult, Share
from horizon.modules.planning.domain.grid import Hierarchy, Level
from horizon.modules.planning.http.comments import PersonOut

router = api_router(tags=["planning"])


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ShareOut(_Model):
    units: float
    percent: float | None = Field(description="Of what was sold; null when that is not above zero")

    @classmethod
    def of(cls, share: Share) -> ShareOut:
        return cls(units=share.units, percent=share.percent)


class ErrorOut(ShareOut):
    by_period: list[ShareOut]

    @classmethod
    def at(cls, result: LevelResult, values: Sequence[float]) -> ErrorOut:
        total = result.total(values)
        by_period = [ShareOut.of(one) for one in result.by_period(values)]
        return cls(units=total.units, percent=total.percent, by_period=by_period)


class AdjusterOut(_Model):
    person: PersonOut | None = Field(description="Null for all those whose part the caller does not see, as one")
    added: ErrorOut = Field(
        description="How much less error their edits left, each judged by the numbers it found: below zero when they "
        "took the plan further from what was sold. The parts add up to `added` of the plan"
    )


class FvaOut(_Model):
    plan_version_id: UUID
    plan_status: str
    hierarchy: Hierarchy | None = Field(description="Null: each series on its own")
    level: int | None
    demand_type: DemandType | None
    measured_at: datetime | None = Field(
        description="Null while the plan was not compared with what was sold: only a frozen one is, once a period of "
        "it has ended and its demand has arrived"
    )
    awaits: Awaits | None = Field(
        default=None,
        description="Without a result, why: `freeze`, the plan is not frozen; `period`, the first period that counts "
        "is not over; `demand`, what was sold in it did not arrive, or the day's comparison did not run; "
        "`published_late`, no period that could count began after the publication; `demand_late`, nothing arrived "
        "while the plan took it; `level`, the plan has a result, and not at this level. Null with a result, and when "
        "it is not known",
    )
    expected_from: date | None = Field(
        default=None, description="With `period`: the day after the last of that period, when it is over"
    )
    snapshot_version: int | None = Field(description="Of the demand history that it was compared with")
    final: bool = Field(description="Whether later corrections of the demand change nothing any more")
    periods: list[date] = Field(description="The start of each period that counts, the order of every `by_period`")
    sold: list[float]
    compared: list[int] = Field(description="By period, the series compared")
    missing: list[int] = Field(description="By period, the series left out for want of a record")
    censored: list[int] = Field(description="By period, the series left out because stock ran short")
    forecast_error: ErrorOut | None = Field(description="Of the statistical forecast; `percent` is its WAPE")
    plan_error: ErrorOut | None = Field(description="Of the plan, with its edits")
    added: ErrorOut | None = Field(description="The forecast's error less the plan's: the forecast value added")
    adjusters: list[AdjusterOut] | None = Field(description="Null for an API key")


@router.get(
    "/plan-versions/{plan_version_id}/fva",
    dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)],
)
@raises(PlanVersionNotFound, InvalidGridQuery, DemandTypeRequired)
async def read_fva(
    plan_version_id: UUID,
    identity: Identity,
    database: Database,
    hierarchy: Annotated[
        Hierarchy | None, Query(description="Measure at a level of this hierarchy; without it, each series on its own")
    ] = None,
    level: Annotated[
        int | None, Query(ge=1, le=8, description="Of the hierarchy; 1, its members, unless named")
    ] = None,
    demand_type: Annotated[DemandType | None, Query(description="Needed when the plan has several")] = None,
) -> FvaOut:
    """How far the forecast and the plan were from what was sold, at one level, and what each adjuster's edits did to
    that. Edits that cancel out inside a node change nothing at its level, so each level has its own answer."""
    if hierarchy is None and level is not None:
        raise InvalidGridQuery("a level is one of a hierarchy: name it")
    at = None if hierarchy is None else Level(hierarchy, level or 1)
    found = await service.read_fva(
        database,
        identity.tenant,
        plan_version_id,
        at,
        demand_type,
        reader=None if identity.is_key else identity.user_id,
        sees_all=Permission.PLANS_PUBLISH in identity.permissions,
        now=datetime.now(UTC),
    )
    return _answer(found, at, is_key=identity.is_key)


def _answer(found: service.Fva, at: Level | None, *, is_key: bool) -> FvaOut:
    result, measured = found.result, found.measured
    errors: dict[str, ErrorOut | None] = {"forecast_error": None, "plan_error": None, "added": None}
    adjusters = []
    if result is not None:
        added = [before - after for before, after in zip(result.forecast_error, result.plan_error, strict=True)]
        errors = {
            "forecast_error": ErrorOut.at(result, result.forecast_error),
            "plan_error": ErrorOut.at(result, result.plan_error),
            "added": ErrorOut.at(result, added),
        }
        adjusters = [
            AdjusterOut(
                person=None if one.user_id is None else PersonOut.of(one.user_id, found.people),
                added=ErrorOut.at(result, one.by_period),
            )
            for one in found.gained
        ]
    return FvaOut(
        plan_version_id=found.version.id,
        plan_status=found.version.status.value,
        hierarchy=None if at is None else at.hierarchy,
        level=None if at is None else at.level,
        demand_type=found.demand_type,
        measured_at=None if measured is None else measured.measured_at,
        awaits=found.awaits,
        expected_from=found.expected_from,
        snapshot_version=None if measured is None else measured.snapshot_version,
        final=found.final,
        periods=list(found.starts),
        sold=[] if result is None else list(result.sold),
        compared=[] if result is None else list(result.counted.compared),
        missing=[] if result is None else list(result.counted.missing),
        censored=[] if result is None else list(result.counted.censored),
        **errors,
        adjusters=None if is_key else adjusters,
    )
