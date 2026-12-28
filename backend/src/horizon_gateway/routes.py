"""`/agent/v1/*`: what a Bridge Agent may do through the ingestion gateway (03-integrations §3.2–3.3).

An agent sends files the way a tenant's user does (`/v1/uploads`), with its certificate in place of a token:
ask for a write-once URL, send the file straight to the lake, say it is sent, poll the upload, ingest it as a
dataset, poll the batch. Every route acts for the tenant and the agent of the verified certificate, and an id of
another tenant's upload or batch is not found (404). Responses carry statuses, codes and counts, never a value
from a file.

Enrolment and rotation (#34, ADR-0022): `POST /enrol` is the one route without a client certificate. It takes a
one-time code and a certificate signing request, and answers the agent's first certificate. `POST /certificate`,
with the current certificate, answers the next one.

Large files (#328): an upload asked for `in_parts` gets a URL per part (`/uploads/{id}/parts/{n}`), so an agent whose
link broke goes on from the first part that it did not send.

Job plans (#507): `GET /plan` hands out the agent's plan as the API signed it. The gateway holds no key that signs one,
so it can hand out an old plan and never make one. An `:ingest` of a file read for a plan names its job, and the gateway
refuses a job that is not approved now. The heartbeat may say how the last run of each job went.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from horizon.core.http.resources import Database, Lake, Workflows
from horizon.core.tenancy import TenantContext
from horizon.modules.ingestion import api as ingestion
from horizon_gateway.authority import AgentAuthority, check_request
from horizon_gateway.identity import enrolment_context

MB = 1024 * 1024
MAX_INT = 2**31 - 1

router = APIRouter(prefix="/agent/v1", tags=["agents"])

Name = Annotated[str, StringConstraints(min_length=1, max_length=255)]
Dataset = Annotated[str, StringConstraints(min_length=1, max_length=64)]
Version = Annotated[str, StringConstraints(min_length=1, max_length=64)]


@dataclass(frozen=True, slots=True)
class AgentSession:
    """The verified agent of a request, and the tenant context its certificate made."""

    context: TenantContext
    agent: ingestion.Agent
    host: str | None


async def _session(request: Request, database: Database) -> AgentSession:
    state = request.app.state
    header = request.headers.get(state.settings.gateway_client_cert_header)
    if state.certificates is None:
        raise ingestion.AgentRefused("this gateway accepts no agent certificate")
    certificate = state.certificates.verify(header)
    state.agent_requests.spend(certificate.agent_id)
    context = TenantContext(certificate.tenant_id)  # from the verified certificate only (08 §4.1)
    agent = await ingestion.authenticate_agent(database, context, certificate.agent_id, certificate.sha256)
    return AgentSession(context, agent, request.client.host if request.client else None)


Session = Annotated[AgentSession, Depends(_session)]


def _starter(workflows: Workflows) -> ingestion.TemporalStarter:
    return ingestion.TemporalStarter(workflows.client, workflows.grants, workflows.runs)


Starter = Annotated[ingestion.TemporalStarter, Depends(_starter)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UploadRequest(_Model):
    filename: Name
    content_type: Name = Field(description="text/csv, or the media type of XLSX or Parquet")
    size: int = Field(gt=0, description="Exact size in bytes; the URL accepts this size only")
    in_parts: bool = Field(default=False, description="Send the file in parts, which can be resumed (#328)")


class UploadTicketOut(_Model):
    upload_id: UUID
    url: str
    headers: dict[str, str]
    expires_at: datetime


class PartsTicketOut(_Model):
    upload_id: UUID
    part_size: int = Field(description="Every part has this size but the last, which has the rest")
    expires_at: datetime = Field(description="Until when parts can be sent; after it, ask for a new upload")


class PartTicketOut(_Model):
    url: str
    headers: dict[str, str]
    expires_at: datetime


ETag = Annotated[str, StringConstraints(pattern=r"^[\x21-\x7e]{1,128}$")]


class CompleteIn(_Model):
    etags: list[ETag] = Field(
        min_length=1, max_length=ingestion.MAX_PARTS, description="What the store answered for each part, in order"
    )


class UploadOut(_Model):
    id: UUID
    status: str
    rejection: str | None
    size: int
    created_at: datetime

    @classmethod
    def of(cls, upload: ingestion.Upload) -> UploadOut:
        rejection = None if upload.rejection is None else upload.rejection.value
        return cls(
            id=upload.id,
            status=upload.status.value,
            rejection=rejection,
            size=upload.size,
            created_at=upload.created_at,
        )


class WindowIn(_Model):
    first: date = Field(description="The first day of the first period that was read")
    last: date = Field(description="The first day of the last period that was read")


class JobIn(_Model):
    mapping_id: UUID = Field(description="The source mapping, from the agent's plan")
    version: int = Field(ge=1, le=MAX_INT)
    window: WindowIn | None = Field(
        default=None, description="The periods the batch replaces, whatever rows it has. Null for master data only"
    )

    def job(self) -> ingestion.Job:
        window = None if self.window is None else ingestion.Window(self.window.first, self.window.last)
        return ingestion.Job(self.mapping_id, self.version, window)


class IngestRequest(_Model):
    dataset: Dataset
    mapping_id: UUID | None = None
    job: JobIn | None = Field(default=None, description="For a file read for a job of the plan; then no `mapping_id`")

    @model_validator(mode="after")
    def _one_mapping(self) -> IngestRequest:
        if self.job is not None and self.mapping_id is not None:
            raise ValueError("give job or mapping_id, not both")
        return self


class BatchOut(_Model):
    id: UUID
    upload_id: UUID
    dataset: str
    status: str
    rows: int | None
    problems: int = Field(description="Rules the file broke; the tenant reads them in the app")
    created_at: datetime
    finished_at: datetime | None

    @classmethod
    def of(cls, batch: ingestion.Batch) -> BatchOut:
        return cls(
            id=batch.id,
            upload_id=batch.upload_id,
            dataset=batch.dataset,
            status=batch.status.value,
            rows=batch.rows,
            problems=len(batch.problems),
            created_at=batch.created_at,
            finished_at=batch.finished_at,
        )


class JobReportIn(_Model):
    mapping_id: UUID
    version: int = Field(ge=1, le=MAX_INT)
    code: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,39}$")] = Field(
        description="`ok`, or why the run sent nothing"
    )
    database_code: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9]{1,10}$")] | None = Field(
        default=None, description="The database's own error number; never its message"
    )
    at: AwareDatetime
    read_through: date | None = Field(default=None, description="The last period whose rows are committed")


class HeartbeatIn(_Model):
    version: Version | None = None
    jobs: list[JobReportIn] = Field(default_factory=list, max_length=ingestion.MAX_ACTIVE_PER_AGENT)


class PlanOut(_Model):
    version: int
    document: str = Field(description="JSON, exactly as it was signed")
    signature: str = Field(description="Base64 of the ECDSA P-256 signature (DER)")
    public_key: str = Field(description="Base64 of the DER key. Trust it only by the fingerprint kept at enrolment")

    @classmethod
    def of(cls, plan: ingestion.SignedPlan) -> PlanOut:
        return cls(
            version=plan.version,
            document=plan.document,
            signature=base64.b64encode(plan.signature).decode(),
            public_key=base64.b64encode(plan.public_key).decode(),
        )


Csr = Annotated[str, StringConstraints(min_length=1, max_length=4_096)]


class EnrolIn(_Model):
    code: Annotated[str, StringConstraints(min_length=1, max_length=256)] = Field(
        description="The one-time code a tenant admin created for this agent"
    )
    csr: Csr = Field(description="PEM certificate signing request for the agent's ECDSA P-256 key")


class CertificateIn(_Model):
    csr: Csr = Field(description="PEM certificate signing request for the agent's new ECDSA P-256 key")


class CertificateOut(_Model):
    certificate: str = Field(description="PEM chain: the agent's certificate, then the agent CA")
    expires_at: datetime


def _authority(request: Request) -> AgentAuthority:
    authority: AgentAuthority | None = request.app.state.authority
    if authority is None:
        raise ingestion.AgentRefused("this gateway enrols no agent")
    return authority


Authority = Annotated[AgentAuthority, Depends(_authority)]


@router.post("/enrol", status_code=201)
async def enrol(body: EnrolIn, request: Request, authority: Authority, database: Database) -> CertificateOut:
    """Spend a one-time enrolment code for the agent's first certificate. No client certificate: the code is the
    credential. A wrong, spent, expired or revoked code is the same `401 agent_refused`."""
    host = request.client.host if request.client else None
    request.app.state.enrolments.spend(host or "unknown")
    csr = check_request(body.csr)
    code = ingestion.EnrolmentCode.parse(body.code)
    issued = await ingestion.enrol_agent(
        database,
        enrolment_context(code),
        code,
        lambda agent_id: authority.issue(csr, code.tenant_id, agent_id),
        host=host,
    )
    return CertificateOut(certificate=issued.chain_pem, expires_at=issued.expires_at)


@router.post("/certificate", status_code=201)
async def rotate(body: CertificateIn, session: Session, authority: Authority, database: Database) -> CertificateOut:
    """The agent's next certificate. Its current one works until the agent first uses the new one."""
    csr = check_request(body.csr)
    tenant_id = session.context.tenant_id
    issued = await ingestion.rotate_certificate(
        database,
        session.context,
        session.agent,
        lambda agent_id: authority.issue(csr, tenant_id, agent_id),
        host=session.host,
    )
    return CertificateOut(certificate=issued.chain_pem, expires_at=issued.expires_at)


@router.post("/uploads", status_code=201)
async def create_upload(
    body: UploadRequest, request: Request, session: Session, database: Database, lake: Lake
) -> UploadTicketOut | PartsTicketOut:
    """A write-once URL for exactly `size` bytes, or with `in_parts` the size of the parts to ask URLs for, within the
    tenant's quotas (`429 quota_exceeded`)."""
    settings = request.app.state.settings
    ticket = await ingestion.request_agent_upload(
        database,
        lake,
        session.context,
        session.agent,
        filename=body.filename,
        content_type=body.content_type,
        size=body.size,
        max_bytes=settings.limits.upload_mb * MB,
        quotas=request.app.state.quotas,
        host=session.host,
        in_parts=body.in_parts,
    )
    if isinstance(ticket, ingestion.PartsTicket):
        return PartsTicketOut(upload_id=ticket.upload_id, part_size=ticket.part_size, expires_at=ticket.expires_at)
    return UploadTicketOut(
        upload_id=ticket.upload_id, url=ticket.url, headers=dict(ticket.headers), expires_at=ticket.expires_at
    )


@router.post("/uploads/{upload_id}/parts/{number}", status_code=201)
async def request_part(
    upload_id: UUID,
    number: Annotated[int, Path(ge=1, le=ingestion.MAX_PARTS)],
    request: Request,
    session: Session,
    database: Database,
    lake: Lake,
) -> PartTicketOut:
    """A URL for one part of an upload in parts. Asking again gives another: a part sent twice replaces itself.
    `409 upload_expired` when the upload is too old to go on with, `429 quota_exceeded` when it was left for a while and
    the tenant has no open upload to spare."""
    quotas = request.app.state.quotas
    part = await ingestion.request_part(database, lake, session.context, upload_id, number, quotas=quotas)
    return PartTicketOut(url=part.url, headers=dict(part.headers), expires_at=part.expires_at)


@router.post("/uploads/{upload_id}:abort", status_code=204)
async def abort_upload(upload_id: UUID, session: Session, database: Database, lake: Lake) -> Response:
    """The agent will not finish this upload: delete the parts it sent. Safe to repeat."""
    await ingestion.abort_parts(database, lake, session.context, upload_id)
    return Response(status_code=204)


@router.post("/uploads/{upload_id}:complete", status_code=202)
async def complete_upload(
    upload_id: UUID,
    session: Session,
    database: Database,
    lake: Lake,
    starter: Starter,
    body: CompleteIn | None = None,
) -> UploadOut:
    """The file is sent: inspect it. Poll the upload for the result. An upload in parts names them, and they are joined
    first. Safe to repeat."""
    await ingestion.join_parts(database, lake, session.context, upload_id, None if body is None else body.etags)
    return UploadOut.of(await ingestion.complete_upload(database, starter, session.context, upload_id))


@router.get("/uploads/{upload_id}")
async def read_upload(upload_id: UUID, session: Session, database: Database) -> UploadOut:
    return UploadOut.of(await ingestion.get_upload(database, session.context, upload_id))


@router.post("/uploads/{upload_id}:ingest", status_code=202)
async def ingest_upload(
    upload_id: UUID, body: IngestRequest, session: Session, database: Database, starter: Starter
) -> BatchOut:
    """Stage the inspected upload as a batch of `dataset`. Idempotent per upload. With `job`, only while that version
    of the mapping is approved for this agent."""
    job = None if body.job is None else ingestion.AgentJob(session.agent.id, body.job.job())
    batch = await ingestion.start_ingestion(
        database,
        starter,
        session.context,
        upload_id,
        dataset=body.dataset,
        mapping_id=body.mapping_id,
        actor=ingestion.agent_actor(session.agent, host=session.host),
        job=job,
    )
    return BatchOut.of(batch)


@router.get("/batches/{batch_id}")
async def read_batch(batch_id: UUID, session: Session, database: Database) -> BatchOut:
    return BatchOut.of(await ingestion.get_batch(database, session.context, batch_id))


@router.get("/plan", response_model=PlanOut)
async def read_plan(
    session: Session, database: Database, known: Annotated[int | None, Query(ge=1, le=2**62)] = None
) -> PlanOut | Response:
    """The agent's signed job plan. `204` when it is the version that `known` names, and `404` before a tenant admin
    approves the first mapping of this agent."""
    plan = await ingestion.read_agent_plan(database, session.context, session.agent, known=known)
    return Response(status_code=204) if plan is None else PlanOut.of(plan)


@router.post("/heartbeat", status_code=204)
async def heartbeat(body: HeartbeatIn, session: Session, database: Database) -> Response:
    """The agent is alive, at this version, and how the last run of its jobs went. A job that is not the agent's is
    ignored."""
    await ingestion.heartbeat(database, session.context, session.agent, version=body.version)
    reports = {
        one.mapping_id: ingestion.JobReport(one.code, one.version, one.at, one.database_code, one.read_through)
        for one in body.jobs
    }
    await ingestion.report_runs(database, session.context, session.agent, reports)
    return Response(status_code=204)
