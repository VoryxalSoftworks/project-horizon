"""Bridge Agents as the ingestion gateway sees them (issue #103, 03-integrations §3.3, ADR-0014).

The gateway verifies an agent's client certificate and makes the tenant context from it; everything else is here,
inside that context:

- `create_agent` (the API, for a tenant admin) records a pending agent and returns its one-time enrolment code.
  `enrol_agent` (the gateway) spends the code: the issuer signs the agent's first certificate and the agent becomes
  active, in one transaction. `rotate_certificate` signs the next one (ADR-0022).
- `register_agent` records an agent with a certificate's SHA-256 directly (tests and operators).
- `list_agents` and `revoke_agent` (the API) show the tenant its agents and end one. What an agent sent before stays,
  and a batch that was accepted finishes.
- `authenticate_agent` is the record check behind every request: the agent exists, is active, and the certificate
  is its current one or the one its last rotation signed. The first request with the latter makes it current.
  Anything else is the same `AgentRefused` (401), so a refusal tells nothing.
- `request_agent_upload` spends the tenant's quotas and records the upload in one transaction, under a per-tenant
  lock: over a quota nothing is recorded. The rest of the flow (complete, ingest, read) is the user flow's,
  with the agent as the actor.
- `heartbeat` records the agent's version and when it was last seen, at most once a minute.
"""

from __future__ import annotations

import base64
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.ingestion.application.parts import PartsTicket, request_parts_in
from horizon.modules.ingestion.application.uploads import UploadTicket, request_upload_in
from horizon.modules.ingestion.domain.agents import (
    ENROLMENT_TTL,
    MAX_VERSION,
    Agent,
    AgentInfo,
    AgentNotFound,
    AgentQuotas,
    AgentRefused,
    AgentStatus,
    EnrolmentCode,
    InvalidAgent,
    IssuedCertificate,
    NewAgent,
    check_fingerprint,
    check_name,
    check_quotas,
)
from horizon.modules.ingestion.domain.uploads import UPLOAD_URL_TTL
from horizon.modules.ingestion.infrastructure import agents_table

AGENT = "agent"  # the audit target's type


def agent_actor(agent: Agent, *, host: str | None = None) -> Actor:
    return Actor.agent(str(agent.id), host=host)


async def register_agent(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    name: str,
    certificate_sha256: str,
    actor: Actor,
    agent_id: UUID | None = None,
) -> Agent:
    """Record an agent whose current certificate has this SHA-256. `agent_id` is the id its certificate names;
    a new one by default."""
    name, fingerprint = check_name(name), check_fingerprint(certificate_sha256)
    async with unit_of_work.transaction(context) as conn:
        agent = await agents_table.insert_agent(
            conn, context.tenant_id, agent_id or uuid7(), name=name, certificate_sha256=fingerprint
        )
        await record(conn, context.tenant_id, actor, "agent.registered", target=(AGENT, agent.id))
    return agent


# Signs a certificate for the agent with this id (the gateway's agent CA, ADR-0022).
type Issuer = Callable[[UUID], IssuedCertificate]


def new_code(tenant_id: UUID) -> EnrolmentCode:
    secret = base64.b32encode(secrets.token_bytes(20)).decode().lower()
    return EnrolmentCode(tenant_id, secret)


async def create_agent(unit_of_work: UnitOfWork, context: TenantContext, *, name: str, actor: Actor) -> NewAgent:
    """A pending agent and its one-time enrolment code, valid for `ENROLMENT_TTL`. The code is returned here only:
    its SHA-256 is stored, never the code."""
    name = check_name(name)
    agent_id, code = uuid7(), new_code(context.tenant_id)
    now = datetime.now(UTC)
    expires_at = now + ENROLMENT_TTL
    async with unit_of_work.transaction(context) as conn:
        await agents_table.insert_pending(
            conn, context.tenant_id, agent_id, name=name, code_sha256=code.secret_sha256, expires_at=expires_at
        )
        await record(conn, context.tenant_id, actor, "agent.created", target=(AGENT, agent_id))
    agent = Agent(agent_id, name, None, AgentStatus.PENDING, None, now, None)
    return NewAgent(agent, code, expires_at)


async def enrol_agent(
    unit_of_work: UnitOfWork, context: TenantContext, code: EnrolmentCode, issue: Issuer, *, host: str | None = None
) -> IssuedCertificate:
    """Spend the code: sign the agent's first certificate and make it active. The context is the code's tenant
    (the gateway makes it, `horizon_gateway.identity`); the code must match a pending agent of that tenant, under
    RLS, before anything is signed. A wrong, spent, expired or revoked code is the same `AgentRefused`."""
    if context.tenant_id != code.tenant_id:
        raise AgentRefused("the enrolment code is for another tenant")
    async with unit_of_work.transaction(context) as conn:
        agent = await agents_table.take_enrolment(conn, code.secret_sha256)
        if agent is None:
            raise AgentRefused("the enrolment code enrols nothing")
        issued = issue(agent.id)
        await agents_table.activate(conn, agent.id, sha256=issued.sha256, expires_at=issued.expires_at)
        actor = Actor.agent(str(agent.id), host=host)
        await record(conn, context.tenant_id, actor, "agent.enrolled", target=(AGENT, agent.id))
    return issued


async def rotate_certificate(
    unit_of_work: UnitOfWork, context: TenantContext, agent: Agent, issue: Issuer, *, host: str | None = None
) -> IssuedCertificate:
    """Sign the agent's next certificate. The current one keeps working until the agent first uses the new one,
    so an answer lost on the way leaves the agent as it was; it asks again and the newer one replaces it."""
    issued = issue(agent.id)
    async with unit_of_work.transaction(context) as conn:
        if not await agents_table.set_next(conn, agent.id, sha256=issued.sha256, expires_at=issued.expires_at):
            raise AgentRefused("the agent is not active")
        actor = agent_actor(agent, host=host)
        await record(conn, context.tenant_id, actor, "agent.certificate_signed", target=(AGENT, agent.id))
    return issued


async def list_agents(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[AgentInfo], str | None]:
    """One page of the tenant's agents, the newest first, revoked ones included."""
    async with unit_of_work.transaction(context) as conn:
        return await agents_table.list_info(conn, page)


async def revoke_agent(unit_of_work: UnitOfWork, context: TenantContext, agent_id: UUID, *, actor: Actor) -> AgentInfo:
    """From the next request on the agent's certificates and its unused code act for nobody. It is final: a server
    comes back as a new agent. Idempotent; raises `AgentNotFound`. Needs the API's role."""
    async with unit_of_work.transaction(context) as conn:
        if await agents_table.revoke(conn, agent_id):
            await record(conn, context.tenant_id, actor, "agent.revoked", target=(AGENT, agent_id))
        agent = await agents_table.read_info(conn, agent_id)
    if agent is None:
        raise AgentNotFound("no such agent")
    return agent


async def authenticate_agent(
    unit_of_work: UnitOfWork, context: TenantContext, agent_id: UUID, certificate_sha256: str
) -> Agent:
    """The agent this certificate acts for. Raises `AgentRefused` when there is none."""
    async with unit_of_work.transaction(context) as conn:
        agent = await agents_table.read_working_agent(conn, agent_id)
        if agent is None or not agent.accepts(certificate_sha256):
            raise AgentRefused("the certificate acts for no active agent")
        if agent.switches_to(certificate_sha256):
            if await agents_table.switch_certificate(conn, agent.id, certificate_sha256):
                await record(
                    conn, context.tenant_id, agent_actor(agent), "agent.certificate_rotated", target=(AGENT, agent.id)
                )
            # Not switched: another request did it at the same moment, or the agent was revoked meanwhile.
            agent = await agents_table.read_agent(conn, agent_id)
            if agent is None or not agent.accepts(certificate_sha256):
                raise AgentRefused("the certificate acts for no active agent")
    return agent


async def heartbeat(unit_of_work: UnitOfWork, context: TenantContext, agent: Agent, *, version: str | None) -> None:
    if version is not None and not 1 <= len(version) <= MAX_VERSION:
        raise InvalidAgent(f"an agent's version has 1 to {MAX_VERSION} characters")
    if agent.seen_due(datetime.now(UTC)) or (version is not None and version != agent.version):
        async with unit_of_work.transaction(context) as conn:
            await agents_table.mark_seen(conn, agent.id, version=version)


async def request_agent_upload(
    unit_of_work: UnitOfWork,
    storage: ObjectStorage,
    context: TenantContext,
    agent: Agent,
    *,
    filename: str,
    content_type: str,
    size: int,
    max_bytes: int,
    quotas: AgentQuotas,
    host: str | None = None,
    in_parts: bool = False,
) -> UploadTicket | PartsTicket:
    """`request_upload` for an agent, within the tenant's quotas: for the whole file or, with `in_parts`, for one that
    arrives in parts (`application.parts`). Raises `QuotaExceeded`, and records nothing, when it would pass one."""
    async with unit_of_work.transaction(context) as conn:
        await agents_table.lock_quotas(conn, context.tenant_id)
        used = await agents_table.usage(conn, upload_url_seconds=int(UPLOAD_URL_TTL.total_seconds()))
        check_quotas(quotas, used, size, datetime.now(UTC))
        ask = request_parts_in if in_parts else request_upload_in
        return await ask(
            conn,
            storage,
            context,
            filename=filename,
            content_type=content_type,
            size=size,
            max_bytes=max_bytes,
            actor=agent_actor(agent, host=host),
        )
