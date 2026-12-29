"""`/v1/source-mappings`: which table of a customer's database feeds which dataset, through which Bridge Agent (issue
#507, 03-integrations §3.4).

A tenant admin writes a mapping and approves a version of it, and the API then signs the agent's job plan. No body has a
field for SQL, an address, a user or a password, and a request with an unknown field is refused. Every role reads them.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, StringConstraints

from horizon.core.auditing import audited
from horizon.core.canonical.contracts import BUCKETS, CONTRACTS, Bucket, InvalidGrain
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import no_planning_data
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.ingestion.application import source_mappings as service
from horizon.modules.ingestion.application.plan_signer import PlanSigner
from horizon.modules.ingestion.domain.agent_plans import AgentPlansUnavailable
from horizon.modules.ingestion.domain.agents import AgentNotFound, InvalidAgent
from horizon.modules.ingestion.domain.source_mappings import (
    MAX_FILTERS,
    MAX_VALUES,
    ColumnKind,
    FilterOp,
    InvalidSourceMapping,
    JobReport,
    MappingStatus,
    MappingVersion,
    SourceMapping,
    SourceMappingConflict,
    SourceMappingInfo,
    SourceMappingLimitReached,
    SourceMappingNotFound,
    WatermarkKind,
)

router: APIRouter = api_router(
    tags=["ingestion"], dependencies=[Depends(no_planning_data("how a source's columns are read, and no row of it"))]
)

Text = Annotated[str, StringConstraints(min_length=1, max_length=256)]
Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128)]
Version = Annotated[int, Path(ge=1, le=2**31 - 1)]

_OVERLAP: dict[WatermarkKind, int] = {"time": 24, "number": 10_000}
_PERIODS: dict[Bucket, int] = {"day": 35, "week": 5, "month": 2}
_FULL_EVERY_DAYS = 7


@raises(AgentPlansUnavailable)
def plan_signer(request: Request) -> PlanSigner:
    signer = getattr(request.app.state, "plan_signer", None)
    if not isinstance(signer, PlanSigner):
        raise AgentPlansUnavailable("no plan key is configured here")
    return signer


Signer = Annotated[PlanSigner, Depends(plan_signer)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RelationModel(_Model):
    """A table or a view. What needs a join or an expression is a view that the customer's DBA makes."""

    schema_name: Identifier = Field(alias="schema")
    name: Identifier


class ColumnSourceModel(_Model):
    kind: ColumnKind = Field(
        description="column: its value. sum: its values added up over the grain. constant: `value` in every row. "
        "today: the database's current day, for a stock balance without history"
    )
    value: Text | None = Field(default=None, description="The column's name, or the constant; null for today")


class FilterModel(_Model):
    column: Identifier
    op: FilterOp = Field(description="ne keeps the rows where the column is null")
    values: list[StrictStr | StrictInt] = Field(
        default_factory=list, max_length=MAX_VALUES, description="One for eq and ne, up to 100 for in, none for is_null"
    )


class SourceGrainModel(_Model):
    keys: list[Identifier] = Field(min_length=1, max_length=16, description="The canonical key columns")
    bucket: Bucket = Field(description=f"The length of a period: {', '.join(BUCKETS)}")


class WatermarkModel(_Model):
    """A column that grows each time a row changes. It tells the agent which periods to read again."""

    column: Identifier
    kind: WatermarkKind = Field(description="time: a date or a timestamp. number: a whole number")
    overlap: int | None = Field(
        default=None,
        ge=0,
        lt=2**31,
        description="How far before the last mark to look again: hours, 24 by default, or units, 10,000 by default",
    )


class RereadModel(_Model):
    periods: int = Field(ge=1, le=366, description="The last periods, read again on each run")
    full_every_days: int = Field(ge=1, le=31, description="Everything is read again this often")


class ScheduleModel(_Model):
    """One of the two."""

    every_minutes: int | None = Field(default=None, ge=15, le=1_440)
    daily_at: Annotated[str, StringConstraints(pattern=r"^\d{2}:\d{2}$")] | None = Field(
        default=None, description="HH:MM on the clock of the agent's machine"
    )


class SourceMappingModel(_Model):
    source: Annotated[str, StringConstraints(min_length=1, max_length=32)] = Field(
        description="The name the customer's IT gave the database on the agent's machine. Its address, user and "
        "password stay there"
    )
    dataset: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    relation: RelationModel
    columns: dict[Identifier, ColumnSourceModel] = Field(
        min_length=1, max_length=64, description="Canonical column → where it comes from"
    )
    filters: list[FilterModel] = Field(
        default_factory=list, max_length=MAX_FILTERS, description="All of them hold for a row that is read"
    )
    grain: SourceGrainModel | None = Field(default=None, description="Required for a dataset with periods")
    watermark: WatermarkModel | None = Field(
        default=None, description="Without one, each run reads the last periods and the full read finds the rest"
    )
    history_from: date | None = Field(default=None, description="The first day of the first period to read")
    reread: RereadModel | None = Field(
        default=None, description="By default the last 35 days, 5 weeks or 2 months, and everything every 7 days"
    )
    schedule: ScheduleModel
    text_dates: bool = Field(default=False, description="The dates are text, YYYYMMDD")
    time_zone: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = Field(
        default=None, description="An IANA zone: on its calendar an instant with a time zone is a day"
    )

    def mapping(self) -> SourceMapping:
        content: dict[str, Any] = self.model_dump(mode="json", by_alias=True)
        if self.watermark is not None and self.watermark.overlap is None:
            content["watermark"]["overlap"] = _OVERLAP[self.watermark.kind]
        if self.reread is None and self.grain is not None and self._has_history():
            content["reread"] = {"periods": _PERIODS[self.grain.bucket], "full_every_days": _FULL_EVERY_DAYS}
        return SourceMapping.from_dict(content)

    def _has_history(self) -> bool:
        contract = CONTRACTS.get(self.dataset)
        if contract is None or contract.fact is None:
            return False
        period = self.columns.get(contract.fact.period)
        return period is None or period.kind != "today"


class SourceMappingIn(_Model):
    name: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    agent_id: UUID = Field(description="The Bridge Agent that reads the source. A mapping keeps its agent")
    mapping: SourceMappingModel


class JobReportOut(_Model):
    code: str = Field(description="`ok`, or why the run sent nothing")
    version: int
    at: datetime
    database_code: str | None = Field(description="The database's own error number")
    read_through: date | None = Field(description="The last period whose rows are committed")

    @classmethod
    def of(cls, report: JobReport) -> JobReportOut:
        return cls.model_validate(report, from_attributes=True)


class SourceMappingOut(_Model):
    id: UUID
    name: str
    agent_id: UUID
    dataset: str
    status: MappingStatus = Field(
        description="draft until a version is approved; active while its agent runs it; paused until one is approved "
        "again"
    )
    latest_version: int
    approved_version: int | None = Field(description="The one the agent runs while the mapping is active")
    created_at: datetime
    last_run: JobReportOut | None = Field(description="As the agent reported it; null before the first")

    @classmethod
    def of(cls, info: SourceMappingInfo) -> SourceMappingOut:
        return cls(
            id=info.id,
            name=info.name,
            agent_id=info.agent_id,
            dataset=info.dataset,
            status=info.status,
            latest_version=info.latest_version,
            approved_version=info.approved_version,
            created_at=info.created_at,
            last_run=None if info.last_run is None else JobReportOut.of(info.last_run),
        )


class SourceMappingVersionOut(_Model):
    version: int
    sha256: str = Field(description="Of the mapping's canonical JSON; the approval in the audit log names it")
    created_at: datetime
    approved_at: datetime | None = Field(description="Its last approval")
    mapping: SourceMappingModel

    @classmethod
    def of(cls, one: MappingVersion) -> SourceMappingVersionOut:
        return cls(
            version=one.version,
            sha256=one.sha256,
            created_at=one.created_at,
            approved_at=one.approved_at,
            mapping=SourceMappingModel.model_validate(one.mapping.as_dict()),
        )


class PlanKeyOut(_Model):
    fingerprint: str = Field(description="For `horizon-agent trust`, on an agent enrolled before it was in the code")


MANAGE = Depends(require_permission(Permission.CONNECTORS_MANAGE))
READ = Depends(require_permission(Permission.DATA_READ))


@router.post("/source-mappings", status_code=201, response_model=SourceMappingOut, dependencies=[MANAGE])
@audited("source_mapping.created")
@raises(InvalidSourceMapping, InvalidGrain, AgentNotFound, InvalidAgent, SourceMappingLimitReached)
async def create_source_mapping(
    body: SourceMappingIn,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
) -> Response:
    """A draft, at version 1. Nothing runs before a version is approved."""
    mapping = body.mapping.mapping()
    async with database.transaction(identity.tenant) as connection:

        async def create() -> Response:
            info = await service.create_mapping_in(
                connection, identity.tenant, agent_id=body.agent_id, name=body.name, mapping=mapping, actor=actor
            )
            return JSONResponse(SourceMappingOut.of(info).model_dump(mode="json"), status_code=201)

        return await idempotent.respond(connection, create)


@router.get("/source-mappings", dependencies=[READ])
@raises()
async def list_source_mappings(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[SourceMappingOut]:
    """The tenant's source mappings, the newest first, and how the last run of each went."""
    found, cursor = await service.list_mappings(database, identity.tenant, page)
    return CursorPage(items=[SourceMappingOut.of(one) for one in found], next_cursor=cursor)


@router.get("/source-mappings/{source_mapping_id}/versions", dependencies=[READ])
@raises(SourceMappingNotFound)
async def list_source_mapping_versions(
    source_mapping_id: UUID, identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[SourceMappingVersionOut]:
    """What each version of the mapping says, the newest first."""
    found, cursor = await service.list_versions(database, identity.tenant, source_mapping_id, page)
    return CursorPage(items=[SourceMappingVersionOut.of(one) for one in found], next_cursor=cursor)


@router.post(
    "/source-mappings/{source_mapping_id}/versions",
    dependencies=[
        MANAGE,
        Depends(not_idempotent("safe to repeat: the content of the latest version makes no other")),
    ],
)
@audited("source_mapping.changed")
@raises(InvalidSourceMapping, InvalidGrain, SourceMappingNotFound, SourceMappingLimitReached)
async def add_source_mapping_version(
    source_mapping_id: UUID, body: SourceMappingModel, identity: Identity, actor: Caller, database: Database
) -> SourceMappingVersionOut:
    """The mapping's next version. The agent goes on with the approved one until this one is approved."""
    made = await service.add_version(database, identity.tenant, source_mapping_id, body.mapping(), actor=actor)
    return SourceMappingVersionOut.of(made)


@router.post(
    "/source-mappings/{source_mapping_id}/versions/{version}:approve",
    dependencies=[
        MANAGE,
        Depends(not_idempotent("safe to repeat: the agent gets the same version again, in a newer plan")),
    ],
)
@audited("source_mapping.approved")
@raises(SourceMappingNotFound, SourceMappingConflict, SourceMappingLimitReached, InvalidAgent, AgentNotFound)
async def approve_source_mapping(  # noqa: PLR0913 - the request's parts
    source_mapping_id: UUID, version: Version, identity: Identity, actor: Caller, database: Database, signer: Signer
) -> SourceMappingOut:
    """Let the agent run this version, an earlier one too: it is in the plan that is signed for the agent now. Its rows
    replace those of the dataset, in the periods it reads. Approving the approved version again makes the agent send
    what it held back because the source lost many rows."""
    info = await service.approve_version(database, signer, identity.tenant, source_mapping_id, version, actor=actor)
    return SourceMappingOut.of(info)


@router.post(
    "/source-mappings/{source_mapping_id}:pause",
    dependencies=[MANAGE, Depends(not_idempotent("safe to repeat: a mapping is paused once"))],
)
@audited("source_mapping.paused")
@raises(SourceMappingNotFound, SourceMappingLimitReached)
async def pause_source_mapping(
    source_mapping_id: UUID, identity: Identity, actor: Caller, database: Database, signer: Signer
) -> SourceMappingOut:
    """Take the mapping out of its agent's plan, until a version is approved again. The rows it sent stay."""
    return SourceMappingOut.of(
        await service.pause_mapping(database, signer, identity.tenant, source_mapping_id, actor=actor)
    )


@router.get("/agent-plan-key", dependencies=[READ])
@raises()
async def read_agent_plan_key(signer: Signer) -> PlanKeyOut:
    """The fingerprint of the key that signs job plans. An agent takes no plan signed with another key."""
    return PlanKeyOut(fingerprint=await signer.fingerprint())
