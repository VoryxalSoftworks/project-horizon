"""HTTP routes of the ingestion module (issues #188 and #17). Keep handlers thin: they call the services in
`application.uploads` with the caller's tenant and map results to the response models below.

- The tenant comes only from the verified access token (`Identity`); an id of another tenant's upload,
  mapping or batch is not found (404), never forbidden, so nothing reveals that it exists.
- Writing (asking for a URL, completing, saving a mapping, ingesting) needs `tenant-admin` or
  `planning-admin`; reading needs any role of the tenant (08 §3, until the identity module's policy engine).
- Responses carry statuses, codes, counts, row numbers and the tenant's own column names, never a value from
  the file. Two exceptions: the data quality counts per series name each series by its codes, or the tenant
  could not act on them, and the rows of a demand snapshot are the validated data itself. The routes log nothing
  of their own.
- A Bridge Agent is created by a tenant admin (`POST /v1/agents`), which answers its one-time enrolment code once
  (#34, ADR-0022). The agent spends the code at the ingestion gateway, never here. Any role lists the tenant's agents
  and a tenant admin revokes one (#329); no answer carries a hash.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from horizon.core.auditing import audited, not_audited
from horizon.core.canonical.contracts import (
    BUCKETS,
    CONTRACTS,
    Bucket,
    ColumnType,
    DatasetContract,
    Grain,
    InvalidGrain,
)
from horizon.core.http.contract import raises
from horizon.core.http.conventions import api_router
from horizon.core.http.data_scope import no_planning_data, whole_tenant
from horizon.core.http.errors import ServingBusy
from horizon.core.http.idempotency import IdempotentRequest, idempotency, not_idempotent
from horizon.core.http.identity import Identity
from horizon.core.http.pagination import CursorPage, PageParams, page_params
from horizon.core.http.permissions import require_permission
from horizon.core.http.resources import Database, Lake, ServingStore, Workflows
from horizon.core.permissions import Permission
from horizon.modules.audit.api import Caller
from horizon.modules.ingestion.application import agents, quality, readiness, serving, snapshots
from horizon.modules.ingestion.application import uploads as service
from horizon.modules.ingestion.application.plan_signer import PlanSigner
from horizon.modules.ingestion.domain.agent_plans import AgentPlansUnavailable
from horizon.modules.ingestion.domain.agents import AgentInfo, AgentNotFound, AgentStatus, InvalidAgent
from horizon.modules.ingestion.domain.errors import (
    AlreadyIngested,
    BatchNotFound,
    InvalidMapping,
    MappingNotFound,
    ReportNotFound,
    SnapshotNotFound,
    SnapshotNotProjected,
    UnsupportedFile,
    UploadNotFound,
    UploadNotReady,
)
from horizon.modules.ingestion.domain.mapping import ColumnMapping, MappingOptions
from horizon.modules.ingestion.domain.quality import SeriesCounts, Severity
from horizon.modules.ingestion.domain.snapshots import DatedVersion
from horizon.modules.ingestion.domain.uploads import Batch, BatchSource, Upload
from horizon.modules.ingestion.infrastructure.quality_tables import StoredReport
from horizon.modules.ingestion.workflows.starter import TemporalStarter

MB = 1024 * 1024
MAX_COLUMNS = 64  # entries of a mapping: more than any dataset has

router = api_router(tags=["ingestion"])

Name = Annotated[str, StringConstraints(min_length=1, max_length=255)]
Dataset = Annotated[str, StringConstraints(min_length=1, max_length=64)]


def _starter(workflows: Workflows) -> TemporalStarter:
    return TemporalStarter(workflows.client, workflows.grants, workflows.runs)


Starter = Annotated[TemporalStarter, Depends(_starter)]


# ---- models ----------------------------------------------------------------------------------------------- #


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UploadRequest(_Model):
    filename: Name = Field(description="The file's name, for the tenant's own reference; never a storage key")
    content_type: Name = Field(description="text/csv, or the media type of XLSX or Parquet")
    size: int = Field(gt=0, description="Exact size in bytes; the URL accepts this size only")


class AgentIn(_Model):
    name: Annotated[str, StringConstraints(min_length=1, max_length=128)] = Field(
        description="The tenant's own name for the agent, such as the plant or server it runs on"
    )


class NewAgentOut(_Model):
    agent_id: UUID
    name: str
    status: str
    enrolment_code: str = Field(description="Give it to `horizon-agent enrol`. Shown once; it works once")
    expires_at: datetime = Field(description="The code stops working after this")


class AgentOut(_Model):
    id: UUID
    name: str
    status: AgentStatus = Field(
        description="pending until its enrolment code is used, then active; revoked is final. A pending agent whose "
        "code expired stays pending"
    )
    version: str | None = Field(description="Of the agent's program, as it last reported it")
    last_seen_at: datetime | None = Field(description="Its last heartbeat, to the minute; null before the first")
    certificate_expires_at: datetime | None = Field(
        description="When its current certificate ends. The agent asks for the next one before that"
    )

    @classmethod
    def of(cls, agent: AgentInfo) -> AgentOut:
        return cls(
            id=agent.id,
            name=agent.name,
            status=agent.status,
            version=agent.version,
            last_seen_at=agent.last_seen_at,
            certificate_expires_at=agent.certificate_expires_at,
        )


class UploadTicketOut(_Model):
    upload_id: UUID
    url: str = Field(description="Send the file here with one PUT, before `expires_at`")
    headers: dict[str, str] = Field(description="Send exactly these headers with the PUT")
    expires_at: datetime


class UploadBatchOut(_Model):
    id: UUID
    dataset: str
    status: str


class UploadOut(_Model):
    id: UUID
    filename: str
    file_format: str
    size: int
    status: str
    rejection: str | None = Field(description="Why the upload was rejected: a stable code")
    header: list[str] | None = Field(description="The file's column names, once inspected")
    created_at: datetime
    batch: UploadBatchOut | None = Field(description="What the upload was ingested as; null until then")

    @classmethod
    def of(cls, upload: Upload) -> UploadOut:
        return cls(
            id=upload.id,
            filename=upload.filename,
            file_format=upload.file_format.value,
            size=upload.size,
            status=upload.status.value,
            rejection=upload.rejection.value if upload.rejection is not None else None,
            header=list(upload.header) if upload.header is not None else None,
            created_at=upload.created_at,
            batch=None
            if upload.batch is None
            else UploadBatchOut(id=upload.batch.id, dataset=upload.batch.dataset, status=upload.batch.status.value),
        )


class DatasetColumnOut(_Model):
    name: str
    type: ColumnType
    required: bool = Field(description="A mapping must map it or give it a value")
    description: str
    allowed: list[str] = Field(description="The only values it takes; empty when any value of its type will do")


class DatasetGrainOut(_Model):
    period: str = Field(description="The column that holds the start of the row's period")
    keys: list[str] = Field(description="The columns a grain may use as keys")
    required_keys: list[str] = Field(description="The ones every grain uses")
    buckets: list[Bucket]


class DatasetOut(_Model):
    name: str
    version: int
    description: str
    columns: list[DatasetColumnOut]
    grain: DatasetGrainOut | None = Field(description="Null for master data, whose mapping declares no grain")

    @classmethod
    def of(cls, contract: DatasetContract) -> DatasetOut:
        fact = contract.fact
        return cls(
            name=contract.name,
            version=contract.version,
            description=contract.description,
            columns=[
                DatasetColumnOut(
                    name=column.name,
                    type=column.type,
                    required=column.required,
                    description=column.description,
                    allowed=list(column.allowed),
                )
                for column in contract.columns
            ],
            grain=None
            if fact is None
            else DatasetGrainOut(
                period=fact.period,
                keys=list(fact.keys),
                required_keys=list(fact.required_keys),
                buckets=list(BUCKETS),
            ),
        )


class DatasetsOut(_Model):
    datasets: list[DatasetOut]


class OptionsIn(_Model):
    date_format: Annotated[str, StringConstraints(max_length=32)] = "%Y-%m-%d"
    decimal_separator: Annotated[str, StringConstraints(max_length=1)] = "."


class GrainIn(_Model):
    """What one row of the file is, for example an item at a location in a week."""

    keys: list[Dataset] = Field(min_length=1, max_length=MAX_COLUMNS, description="The canonical key columns")
    bucket: Bucket = Field(description="The length of a period")


class MappingIn(_Model):
    columns: dict[Dataset, Name] = Field(max_length=MAX_COLUMNS, description="Canonical column → the file's column")
    constants: dict[Dataset, Name] = Field(
        default_factory=dict, max_length=MAX_COLUMNS, description="Canonical column → a value for every row"
    )
    options: OptionsIn = Field(default_factory=OptionsIn)
    grain: GrainIn | None = Field(
        default=None, description="Required for demand_history and inventory_snapshot; refused for other datasets"
    )


class MappingOut(_Model):
    id: UUID
    version: int
    dataset: str
    columns: dict[str, str]
    constants: dict[str, str]
    options: OptionsIn
    grain: GrainIn | None

    @classmethod
    def of(cls, saved: service.SavedMapping) -> MappingOut:
        mapping = saved.mapping
        return cls(
            id=saved.id,
            version=saved.version,
            dataset=mapping.dataset,
            columns=dict(mapping.columns),
            constants=dict(mapping.constants),
            options=OptionsIn(**mapping.options.as_dict()),
            grain=None
            if mapping.grain is None
            else GrainIn(keys=sorted(mapping.grain.keys), bucket=mapping.grain.bucket),
        )


class IngestRequest(_Model):
    dataset: Dataset
    mapping_id: UUID | None = Field(default=None, description="Default: the mapping saved for the file's columns")


class ProblemOut(BaseModel):
    """A rule the file broke: counts and row numbers (from 0, after the header), never values."""

    rule: str
    column: str | None = None
    reason: str | None = None
    rows: int | None = None
    first_rows: list[int] = Field(default_factory=list)


class WindowOut(_Model):
    first: date = Field(description="The first day of the first period")
    last: date = Field(description="The first day of the last period")


class BatchSourceOut(_Model):
    mapping_id: UUID
    version: int
    window: WindowOut | None = Field(
        description="The periods the batch replaces, whatever rows it has; null for master data"
    )

    @classmethod
    def of(cls, source: BatchSource) -> BatchSourceOut:
        window = None if source.window is None else WindowOut(first=source.window.first, last=source.window.last)
        return cls(mapping_id=source.mapping_id, version=source.version, window=window)


class BatchOut(_Model):
    id: UUID
    upload_id: UUID
    dataset: str
    contract_version: int
    mapping_id: UUID
    mapping_version: int
    status: str
    ingest_date: date
    rows: int | None
    problems: list[ProblemOut]
    created_at: datetime
    finished_at: datetime | None
    snapshot_id: UUID | None = Field(
        description="The demand or inventory snapshot the batch made, once it is committed"
    )
    waiting_for: list[str] = Field(
        default_factory=list,
        description="For a validated hierarchy batch: the hierarchy datasets with no validated batch yet. Levels, "
        "nodes and leaves load together once each has one",
    )
    source: BatchSourceOut | None = Field(
        default=None, description="The approved source mapping that a Bridge Agent ran for it; null for a file"
    )

    @classmethod
    def of(cls, batch: Batch) -> BatchOut:
        return cls(
            id=batch.id,
            upload_id=batch.upload_id,
            dataset=batch.dataset,
            contract_version=batch.contract_version,
            mapping_id=batch.mapping_id,
            mapping_version=batch.mapping_version,
            status=batch.status.value,
            ingest_date=batch.ingest_date,
            rows=batch.rows,
            problems=[ProblemOut.model_validate(problem) for problem in batch.problems],
            created_at=batch.created_at,
            finished_at=batch.finished_at,
            snapshot_id=batch.snapshot_id,
            waiting_for=list(batch.waiting_for),
            source=None if batch.source is None else BatchSourceOut.of(batch.source),
        )


class FindingOut(BaseModel):
    """A data quality rule the batch breaks: a count and row numbers (from 0, after the header), never values."""

    rule: str
    severity: Literal["blocking", "warning", "info"]
    column: str | None
    count: int = Field(description="Rows that break the rule; for `gaps`, missing periods")
    first_rows: list[int]


class TotalsOut(BaseModel):
    """Periods of every series, between its first and last row. observed + censored + missing = periods."""

    series: int
    series_with_gaps: int
    periods: int
    observed: int = Field(description="Recorded periods, recorded zeros included")
    zeros: int = Field(description="Periods recorded as zero")
    censored: int = Field(description="Periods limited by a stockout")
    missing: int = Field(description="Periods with no row or marked missing; never zero demand")


class DqReportOut(_Model):
    batch_id: UUID
    dataset: str
    status: str = Field(description="The batch's: validated, or quarantined when a finding is blocking")
    grain: GrainIn | None
    rows: int
    findings: list[FindingOut]
    totals: TotalsOut | None = Field(description="Null for other datasets than demand, and while the grain is broken")
    series_listed: int = Field(description="Series in dq-report/series: at most 50,000, the most missing first")
    created_at: datetime

    @classmethod
    def of(cls, batch: Batch, report: StoredReport) -> DqReportOut:
        return cls(
            batch_id=batch.id,
            dataset=batch.dataset,
            status=batch.status.value,
            grain=None if report.grain is None else GrainIn.model_validate(report.grain),
            rows=report.rows,
            findings=[FindingOut.model_validate(finding.as_dict()) for finding in report.findings],
            totals=None if report.totals is None else TotalsOut.model_validate(report.totals, from_attributes=True),
            series_listed=report.series_listed,
            created_at=report.created_at,
        )


class SeriesOut(BaseModel):
    keys: dict[str, str] = Field(description="The grain's key columns and this series' codes")
    first_period: date
    last_period: date
    periods: int
    observed: int
    zeros: int
    censored: int
    missing: int
    longest_gap: int = Field(description="The most consecutive missing periods")

    @classmethod
    def of(cls, series: SeriesCounts) -> SeriesOut:
        return cls.model_validate(series, from_attributes=True)


class DemandRowOut(BaseModel):
    """One period of one series, as the tenant sent it and the checks accepted it."""

    keys: dict[str, str] = Field(description="The grain's key columns and this series' codes")
    period_start: date
    quantity: float | None = Field(description="Null only when the period is missing")
    value: float | None
    observation_state: str = Field(description="observed, censored (by a stockout) or missing")


# ---- routes ----------------------------------------------------------------------------------------------- #


class DqSettings(_Model):
    referential_integrity: Literal["warning", "blocking"] = Field(
        description="How codes missing from master data count: reported, or the batch is quarantined"
    )


class GrainOut(_Model):
    keys: list[str]
    bucket: Bucket


class InventorySnapshotOut(_Model):
    id: UUID
    grain: GrainOut
    version: int = Field(description="1, 2, 3, … within the grain")
    created_at: datetime
    first_day: date | None = Field(description="The day of its first balance; null when it has none")
    last_day: date | None = Field(description="The day of its last balance; null when it has none")

    @classmethod
    def of(cls, one: DatedVersion) -> InventorySnapshotOut:
        return cls(
            id=one.id,
            grain=GrainOut(keys=sorted(one.grain.keys), bucket=one.grain.bucket),
            version=one.version,
            created_at=one.created_at,
            first_day=None if one.periods is None else one.periods.first,
            last_day=None if one.periods is None else one.periods.last,
        )


class ReadinessPartOut(_Model):
    name: str = Field(description="history_length, coverage, gaps or freshness")
    weight: int = Field(description="Its share of 100 points")
    value: float | None = Field(description="From 0 to 1; null when it cannot be measured, and the others share it")


class GrainReadinessOut(_Model):
    grain: GrainOut
    snapshot_id: UUID
    version: int
    score: int | None = Field(description="From 0 to 100")
    parts: list[ReadinessPartOut]
    first_period: date | None
    last_period: date | None
    series: int
    periods: int = Field(description="Of every series, between its first and last row")
    missing: int = Field(description="Periods with no row, or marked missing")
    items_with_history: int = Field(description="Active items with at least one recorded period")
    active_items: int = Field(description="Active items in master data when the snapshot was made")

    @classmethod
    def of(cls, one: readiness.GrainReadiness) -> GrainReadinessOut:
        snapshot, stats = one.snapshot, one.snapshot.stats
        return cls(
            grain=GrainOut(keys=sorted(snapshot.grain.keys), bucket=snapshot.grain.bucket),
            snapshot_id=snapshot.snapshot_id,
            version=snapshot.version,
            score=one.readiness.score,
            parts=[ReadinessPartOut(name=p.name, weight=p.weight, value=p.value) for p in one.readiness.parts],
            first_period=stats.first_period,
            last_period=stats.last_period,
            series=stats.series,
            periods=stats.periods,
            missing=stats.missing,
            items_with_history=stats.items_with_history,
            active_items=stats.active_items,
        )


class DataReadinessOut(_Model):
    score: int | None = Field(description="The score of the grain committed last; null until there is one")
    as_of: date = Field(description="The day freshness was measured at (UTC)")
    grains: list[GrainReadinessOut] = Field(description="Each grain of demand history, the one committed last first")


@router.post(
    "/agents",
    status_code=201,
    response_model=NewAgentOut,
    dependencies=[
        Depends(require_permission(Permission.CONNECTORS_MANAGE)),
        Depends(not_idempotent("the answer carries a one-time code, which is never stored; a retry makes another")),
        Depends(no_planning_data("it manages the tenant's agents")),
    ],
)
@audited("agent.created")
@raises(InvalidAgent, AgentPlansUnavailable)
async def create_agent(
    body: AgentIn, request: Request, identity: Identity, actor: Caller, database: Database
) -> Response:
    """A pending Bridge Agent and its one-time enrolment code, valid for 24 hours. Only a tenant admin: an agent
    sends data for the whole tenant. The code ends with the agent's id and the fingerprint of the key that signs job
    plans, so that the agent learns both from the tenant's admin and not from the gateway."""
    signer: PlanSigner | None = getattr(request.app.state, "plan_signer", None)
    fingerprint = None if signer is None else await signer.fingerprint()
    new = await agents.create_agent(database, identity.tenant, name=body.name, actor=actor)
    out = NewAgentOut(
        agent_id=new.agent.id,
        name=new.agent.name,
        status=new.agent.status.value,
        enrolment_code=str(new.code) if fingerprint is None else f"{new.code}.{new.agent.id.hex}.{fingerprint}",
        expires_at=new.expires_at,
    )
    headers = {"Cache-Control": "no-store"}
    return JSONResponse(out.model_dump(mode="json"), status_code=201, headers=headers)


@router.get(
    "/agents",
    dependencies=[
        Depends(require_permission(Permission.DATA_READ)),
        Depends(no_planning_data("it lists the tenant's agents")),
    ],
)
@raises()
async def list_agents(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[AgentOut]:
    """The tenant's Bridge Agents, the newest first, revoked ones included."""
    found, cursor = await agents.list_agents(database, identity.tenant, page)
    return CursorPage(items=[AgentOut.of(agent) for agent in found], next_cursor=cursor)


@router.post(
    "/agents/{agent_id}:revoke",
    dependencies=[
        Depends(require_permission(Permission.CONNECTORS_MANAGE)),
        Depends(not_idempotent("safe to repeat: an agent is revoked once")),
        Depends(no_planning_data("it manages the tenant's agents")),
    ],
)
@audited("agent.revoked")
@raises(AgentNotFound)
async def revoke_agent(agent_id: UUID, identity: Identity, actor: Caller, database: Database) -> AgentOut:
    """End a Bridge Agent. From its next request on, its certificate and any unused enrolment code are refused. It is
    final: create a new agent to bring the server back. Data it already sent stays, and a batch that was accepted
    finishes. Revoking it again changes nothing."""
    return AgentOut.of(await agents.revoke_agent(database, identity.tenant, agent_id, actor=actor))


@router.post(
    "/uploads",
    status_code=201,
    response_model=UploadTicketOut,
    dependencies=[Depends(require_permission(Permission.DATA_INGEST)), Depends(whole_tenant)],
)
@audited("upload.requested")
@raises(UnsupportedFile)
async def create_upload(
    body: UploadRequest,
    request: Request,
    identity: Identity,
    actor: Caller,
    idempotent: Annotated[IdempotentRequest, Depends(idempotency)],
    database: Database,
    lake: Lake,
) -> Response:
    """Record an upload and return a write-once URL for exactly `size` bytes; the file goes straight to the
    lake, never through the API."""
    max_bytes = request.app.state.settings.limits.upload_mb * MB
    async with database.transaction(identity.tenant) as connection:

        async def create() -> Response:
            ticket = await service.request_upload_in(
                connection,
                lake,
                identity.tenant,
                filename=body.filename,
                content_type=body.content_type,
                size=body.size,
                max_bytes=max_bytes,
                actor=actor,
            )
            out = UploadTicketOut(
                upload_id=ticket.upload_id, url=ticket.url, headers=dict(ticket.headers), expires_at=ticket.expires_at
            )
            location = {"Location": f"/v1/uploads/{ticket.upload_id}"}
            return JSONResponse(out.model_dump(mode="json"), status_code=201, headers=location)

        return await idempotent.respond(connection, create)


@router.post(
    "/uploads/{upload_id}:complete",
    status_code=202,
    response_model=UploadOut,
    dependencies=[
        Depends(require_permission(Permission.DATA_INGEST)),
        Depends(not_idempotent("safe to repeat: inspection starts once per upload")),
        Depends(whole_tenant),
    ],
)
@not_audited("it starts the inspection, which records its result")
@raises(UploadNotFound)
async def complete_upload(upload_id: UUID, identity: Identity, database: Database, starter: Starter) -> UploadOut:
    """The file is sent: inspect it (size, type from its bytes, checksum, header). Poll the upload for the result."""
    return UploadOut.of(await service.complete_upload(database, starter, identity.tenant, upload_id))


@router.get(
    "/datasets",
    dependencies=[
        Depends(require_permission(Permission.DATA_READ)),
        Depends(no_planning_data("the columns that a file may have")),
    ],
)
@raises()
async def list_datasets() -> DatasetsOut:
    """The canonical datasets a file can be mapped to, and their columns. The same for every tenant."""
    return DatasetsOut(datasets=[DatasetOut.of(contract) for contract in CONTRACTS.values()])


@router.get("/uploads", dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)])
@raises()
async def list_uploads(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[UploadOut]:
    """The tenant's uploads, newest first."""
    found, cursor = await service.list_uploads(database, identity.tenant, page)
    return CursorPage(items=[UploadOut.of(upload) for upload in found], next_cursor=cursor)


@router.get(
    "/uploads/{upload_id}", dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)]
)
@raises(UploadNotFound)
async def read_upload(upload_id: UUID, identity: Identity, database: Database) -> UploadOut:
    return UploadOut.of(await service.get_upload(database, identity.tenant, upload_id))


@router.get(
    "/uploads/{upload_id}/mappings/{dataset}",
    dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)],
)
@raises(UploadNotFound, UploadNotReady, MappingNotFound)
async def read_mapping(upload_id: UUID, dataset: Dataset, identity: Identity, database: Database) -> MappingOut:
    """The tenant's mapping saved for this file's columns and `dataset`."""
    saved = await service.find_mapping(database, identity.tenant, upload_id, dataset)
    if saved is None:
        raise MappingNotFound("no mapping is saved for this dataset and these columns")
    return MappingOut.of(saved)


@router.put(
    "/uploads/{upload_id}/mappings/{dataset}",
    dependencies=[Depends(require_permission(Permission.DATA_INGEST)), Depends(whole_tenant)],
)
@audited("mapping.saved")
@raises(UploadNotFound, UploadNotReady, InvalidMapping, InvalidGrain)
async def save_mapping(
    upload_id: UUID, dataset: Dataset, body: MappingIn, identity: Identity, actor: Caller, database: Database
) -> MappingOut:
    """Save the mapping for this file's columns; the next file with the same columns reuses it. Another mapping
    replaces it at the next version; the same one again changes nothing."""
    mapping = ColumnMapping(
        dataset=dataset,
        columns=body.columns,
        constants=body.constants,
        options=MappingOptions(**body.options.model_dump()),
        grain=None if body.grain is None else Grain(frozenset(body.grain.keys), body.grain.bucket),
    )
    return MappingOut.of(await service.save_mapping(database, identity.tenant, upload_id, mapping, actor=actor))


@router.post(
    "/uploads/{upload_id}:ingest",
    status_code=202,
    response_model=BatchOut,
    dependencies=[
        Depends(require_permission(Permission.DATA_INGEST)),
        Depends(not_idempotent("safe to repeat: one batch per upload")),
        Depends(whole_tenant),
    ],
)
@audited("batch.created")
@raises(UploadNotFound, UploadNotReady, InvalidMapping, InvalidGrain, MappingNotFound, AlreadyIngested)
async def ingest_upload(
    upload_id: UUID, body: IngestRequest, identity: Identity, actor: Caller, database: Database, starter: Starter
) -> BatchOut:
    """Stage the inspected file as one batch of `dataset`. Asking again returns the same batch; asking for
    another dataset or mapping is refused (409)."""
    batch = await service.start_ingestion(
        database, starter, identity.tenant, upload_id, dataset=body.dataset, mapping_id=body.mapping_id, actor=actor
    )
    return BatchOut.of(batch)


@router.get(
    "/batches/{batch_id}", dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)]
)
@raises(BatchNotFound)
async def read_batch(batch_id: UUID, identity: Identity, database: Database) -> BatchOut:
    return BatchOut.of(await service.get_batch(database, identity.tenant, batch_id))


@router.get(
    "/batches/{batch_id}/dq-report",
    dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)],
)
@raises(BatchNotFound, ReportNotFound)
async def read_dq_report(batch_id: UUID, identity: Identity, database: Database) -> DqReportOut:
    """The batch's data quality report. 404 until the batch is checked, and for one that failed before."""
    return DqReportOut.of(*await quality.get_report(database, identity.tenant, batch_id))


@router.get(
    "/batches/{batch_id}/dq-report/series",
    dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)],
)
@raises(BatchNotFound, ReportNotFound)
async def list_dq_series(
    batch_id: UUID, identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[SeriesOut]:
    """What is known about each series' periods, the most missing first."""
    series, cursor = await quality.list_series(database, identity.tenant, batch_id, page)
    return CursorPage(items=[SeriesOut.of(one) for one in series], next_cursor=cursor)


@router.get(
    "/demand-snapshots/{snapshot_id}/rows",
    dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)],
)
@raises(SnapshotNotFound, SnapshotNotProjected, ServingBusy)
async def list_snapshot_rows(
    snapshot_id: UUID,
    identity: Identity,
    database: Database,
    store: ServingStore,
    page: Annotated[PageParams, Depends(page_params)],
    search: Annotated[str | None, Query(min_length=1, max_length=serving.MAX_SEARCH)] = None,
) -> CursorPage[DemandRowOut]:
    """The validated demand history of a snapshot, the newest month first and by series within a file. `search`
    keeps the rows whose item, location, customer or channel code contains it (case ignored)."""
    snapshot, rows, cursor = await serving.list_rows(database, store, identity.tenant, snapshot_id, page, search)
    keys = sorted(snapshot.grain.keys)
    return CursorPage(
        items=[
            DemandRowOut(
                keys={key: row.codes[key] for key in keys},
                period_start=row.period_start,
                quantity=row.quantity,
                value=row.value,
                observation_state=row.observation_state,
            )
            for row in rows
        ],
        next_cursor=cursor,
    )


@router.get(
    "/inventory-snapshots", dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)]
)
@raises()
async def list_inventory_snapshots(
    identity: Identity, database: Database, page: Annotated[PageParams, Depends(page_params)]
) -> CursorPage[InventorySnapshotOut]:
    """The tenant's inventory snapshots, newest first. A forecast run may be given one."""
    found, cursor = await snapshots.list_inventory_snapshots(database, identity.tenant, page)
    return CursorPage(items=[InventorySnapshotOut.of(one) for one in found], next_cursor=cursor)


@router.get(
    "/dq-settings",
    dependencies=[
        Depends(require_permission(Permission.DATA_READ)),
        Depends(no_planning_data("the thresholds of the checks")),
    ],
)
@raises()
async def read_dq_settings(identity: Identity, database: Database) -> DqSettings:
    severity = await quality.get_severity(database, identity.tenant)
    return DqSettings(referential_integrity="blocking" if severity is Severity.BLOCKING else "warning")


@router.put(
    "/dq-settings", dependencies=[Depends(require_permission(Permission.DATA_QUALITY_CONFIGURE)), Depends(whole_tenant)]
)
@audited("dq_settings.changed")
@raises()
async def update_dq_settings(body: DqSettings, identity: Identity, actor: Caller, database: Database) -> DqSettings:
    """Applies to batches checked from now on. Only a tenant admin: blocking can quarantine every upload."""
    severity = Severity(body.referential_integrity)
    await quality.set_severity(database, identity.tenant, severity, actor=actor)
    return body


@router.get("/data-readiness", dependencies=[Depends(require_permission(Permission.DATA_READ)), Depends(whole_tenant)])
@raises()
async def read_data_readiness(identity: Identity, database: Database) -> DataReadinessOut:
    """How ready the tenant's demand history is for forecasting, and the parts of the score."""
    today = datetime.now(UTC).date()
    grains = [
        GrainReadinessOut.of(one) for one in await readiness.get_readiness(database, identity.tenant, today=today)
    ]
    return DataReadinessOut(score=grains[0].score if grains else None, as_of=today, grains=grains)
