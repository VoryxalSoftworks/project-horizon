"""Source mappings and the job plans made of them (issue #507, 03-integrations §3.4).

- The API, for a tenant admin: `create_mapping` and `add_version` write drafts, `approve_version` makes one version the
  one its agent runs, and `pause_mapping` takes the mapping out. The last two sign the agent's plan again in the same
  transaction, so the plan always says what is approved: with no signature, nothing changes.
- The gateway, for an agent: `read_agent_plan` hands out the stored plan, `job_of` checks that a batch is of a job the
  agent may run now, and `report_runs` keeps how the last run of each went.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.ingestion.application.plan_signer import PlanSigner
from horizon.modules.ingestion.domain.agent_plans import (
    AgentPlanNotFound,
    SignedPlan,
    next_version,
    plan_document,
)
from horizon.modules.ingestion.domain.agents import Agent, AgentNotFound, AgentStatus, InvalidAgent
from horizon.modules.ingestion.domain.mapping import ColumnMapping
from horizon.modules.ingestion.domain.source_mappings import (
    MAX_ACTIVE_PER_AGENT,
    MAX_MAPPINGS,
    MAX_VERSIONS,
    InvalidSourceMapping,
    Job,
    JobNotApproved,
    JobReport,
    MappingVersion,
    SourceMapping,
    SourceMappingConflict,
    SourceMappingInfo,
    SourceMappingLimitReached,
    SourceMappingNotFound,
    check_name,
    check_source_mapping,
    check_window,
)
from horizon.modules.ingestion.domain.uploads import BatchSource
from horizon.modules.ingestion.infrastructure import agents_table, tables
from horizon.modules.ingestion.infrastructure import source_mappings_table as store

SOURCE_MAPPING = "source_mapping"  # the audit target's type
type Details = dict[str, str | int | None]


async def create_mapping_in(
    conn: AsyncConnection, context: TenantContext, *, agent_id: UUID, name: str, mapping: SourceMapping, actor: Actor
) -> SourceMappingInfo:
    """A draft, at version 1, in the caller's transaction (an idempotent create records its key in it)."""
    name = check_name(name)
    check_source_mapping(mapping)
    await store.lock(conn, "source_mappings", context.tenant_id)
    if await store.count(conn) >= MAX_MAPPINGS:
        raise SourceMappingLimitReached(f"a tenant has at most {MAX_MAPPINGS} source mappings")
    await _check_agent(conn, agent_id)
    mapping_id = uuid7()
    await store.insert_mapping(conn, context.tenant_id, mapping_id, agent_id=agent_id, name=name, mapping=mapping)
    details: Details = {"dataset": mapping.dataset, "agent_id": str(agent_id), "version": 1, "sha256": mapping.sha256}
    target = (SOURCE_MAPPING, mapping_id)
    await record(conn, context.tenant_id, actor, "source_mapping.created", target=target, details=details)
    return await _read(conn, mapping_id)


async def add_version(
    unit_of_work: UnitOfWork, context: TenantContext, mapping_id: UUID, mapping: SourceMapping, *, actor: Actor
) -> MappingVersion:
    """The mapping's next version, not approved. The same content as the latest one answers that version. The dataset
    stays: another dataset is another mapping."""
    check_source_mapping(mapping)
    async with unit_of_work.transaction(context) as conn:
        info = await _read(conn, mapping_id, for_update=True)
        if info.dataset != mapping.dataset:
            raise InvalidSourceMapping("dataset: a mapping keeps its dataset; make another mapping")
        latest = await _version(conn, mapping_id, info.latest_version)
        if latest.sha256 == mapping.sha256:
            return latest
        if info.latest_version >= MAX_VERSIONS:
            raise SourceMappingLimitReached(f"a source mapping has at most {MAX_VERSIONS} versions")
        version = await store.add_version(conn, context.tenant_id, mapping_id, mapping)
        details: Details = {"version": version, "sha256": mapping.sha256}
        target = (SOURCE_MAPPING, mapping_id)
        await record(conn, context.tenant_id, actor, "source_mapping.changed", target=target, details=details)
        return await _version(conn, mapping_id, version)


async def approve_version(
    unit_of_work: UnitOfWork,
    signer: PlanSigner,
    context: TenantContext,
    mapping_id: UUID,
    version: int,
    *,
    actor: Actor,
) -> SourceMappingInfo:
    """Make this version the one the agent runs, an earlier one too, and sign the agent's plan. Approving the approved
    version again tells the agent to accept what it held back (03 §3.4)."""
    await signer.fingerprint()  # reads the key before the transaction, if it must be read
    async with unit_of_work.transaction(context) as conn:
        agent_id = (await _read(conn, mapping_id)).agent_id  # a mapping never changes its agent
        await store.lock(conn, "agent_plan", agent_id)
        await _read(conn, mapping_id, for_update=True)
        chosen = await _version(conn, mapping_id, version)
        await _check_agent(conn, agent_id)
        column_mapping_id = await _column_mapping(conn, context, chosen)
        try:
            async with conn.begin_nested():
                await store.approve(conn, chosen, column_mapping_id=column_mapping_id)
        except IntegrityError:
            raise SourceMappingConflict(
                "an active mapping already feeds this dataset at this grain; pause it first"
            ) from None
        plan = await _sign_plan(conn, signer, context, agent_id)
        details: Details = {"version": version, "sha256": chosen.sha256, "plan_version": plan.version}
        target = (SOURCE_MAPPING, mapping_id)
        await record(conn, context.tenant_id, actor, "source_mapping.approved", target=target, details=details)
        return await _read(conn, mapping_id)


async def pause_mapping(
    unit_of_work: UnitOfWork, signer: PlanSigner, context: TenantContext, mapping_id: UUID, *, actor: Actor
) -> SourceMappingInfo:
    """Take the mapping out of its agent's plan. From now on the gateway refuses its batches too, so it stops even for
    an agent that does not get the new plan. Pausing a mapping that is not active changes nothing."""
    await signer.fingerprint()
    async with unit_of_work.transaction(context) as conn:
        agent_id = (await _read(conn, mapping_id)).agent_id
        await store.lock(conn, "agent_plan", agent_id)
        if await store.pause(conn, mapping_id):
            agent = await agents_table.read_info(conn, agent_id)
            details: Details = {}
            if agent is not None and agent.status is not AgentStatus.REVOKED:  # a revoked agent gets no plan
                details["plan_version"] = (await _sign_plan(conn, signer, context, agent_id)).version
            target = (SOURCE_MAPPING, mapping_id)
            await record(conn, context.tenant_id, actor, "source_mapping.paused", target=target, details=details)
        return await _read(conn, mapping_id)


async def list_mappings(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[SourceMappingInfo], str | None]:
    async with unit_of_work.transaction(context) as conn:
        return await store.list_info(conn, page)


async def list_versions(
    unit_of_work: UnitOfWork, context: TenantContext, mapping_id: UUID, page: PageParams
) -> tuple[list[MappingVersion], str | None]:
    async with unit_of_work.transaction(context) as conn:
        await _read(conn, mapping_id)
        return await store.list_versions(conn, mapping_id, page)


# ---- for the gateway --------------------------------------------------------------------------------------- #


async def read_agent_plan(
    unit_of_work: UnitOfWork, context: TenantContext, agent: Agent, *, known: int | None = None
) -> SignedPlan | None:
    """The agent's plan as it was signed, or None when it is the version the agent says it has. Raises
    `AgentPlanNotFound` before the first approval."""
    async with unit_of_work.transaction(context) as conn:
        version = await store.plan_version(conn, agent.id)
        if version is not None and version == known:
            return None
        plan = await store.read_plan(conn, agent.id)
    if plan is None:
        raise AgentPlanNotFound("no mapping of this agent was approved")
    return plan


@dataclass(frozen=True, slots=True)
class ApprovedJob:
    """What `start_ingestion` needs of a job: how its file maps to the dataset, and what the batch records."""

    column_mapping_id: UUID
    column_mapping: ColumnMapping
    source: BatchSource


async def job_of(conn: AsyncConnection, agent_id: UUID, dataset: str, job: Job) -> ApprovedJob:
    """The job, if this agent may run this version of it now, for this dataset. Raises `JobNotApproved`, the same for
    every reason, or `InvalidWindow`."""
    found = await store.read_approved(conn, agent_id, job.mapping_id, job.version)
    if found is None or found[0].dataset != dataset:
        raise JobNotApproved("the agent may not run this version of this mapping for this dataset now")
    mapping, column_mapping_id = found
    check_window(mapping, job.window, now=datetime.now(UTC))
    source = BatchSource(job.mapping_id, job.version, job.window)
    return ApprovedJob(column_mapping_id, mapping.column_mapping(), source)


async def report_runs(
    unit_of_work: UnitOfWork, context: TenantContext, agent: Agent, reports: Mapping[UUID, JobReport]
) -> None:
    if len(reports) > MAX_ACTIVE_PER_AGENT:
        raise InvalidAgent(f"an agent reports at most {MAX_ACTIVE_PER_AGENT} jobs")
    if reports:
        async with unit_of_work.transaction(context) as conn:
            await store.write_runs(conn, context.tenant_id, agent.id, reports, now=datetime.now(UTC))


# ---- parts ------------------------------------------------------------------------------------------------- #


async def _sign_plan(conn: AsyncConnection, signer: PlanSigner, context: TenantContext, agent_id: UUID) -> SignedPlan:
    """Sign what is approved in this transaction. The caller holds the lock of the agent's plan."""
    jobs = await store.approved_jobs(conn, agent_id)
    if len(jobs) > MAX_ACTIVE_PER_AGENT:
        raise SourceMappingLimitReached(f"an agent runs at most {MAX_ACTIVE_PER_AGENT} source mappings")
    now = datetime.now(UTC)
    version = next_version(await store.plan_version(conn, agent_id), now)
    plan = await signer.sign(version, plan_document(context.tenant_id, agent_id, version, now, jobs), now)
    await store.write_plan(conn, context.tenant_id, agent_id, plan)
    return plan


async def _column_mapping(conn: AsyncConnection, context: TenantContext, version: MappingVersion) -> UUID:
    """The column mapping of the version's files. Its signature is of the version, not of a header, so no file finds it
    and saving a mapping for a file never changes it."""
    mapping_id, _, _ = await tables.upsert_mapping(
        conn,
        context.tenant_id,
        dataset=version.mapping.dataset,
        header_signature=tables.source_signature(version.mapping_id, version.version),
        mapping=version.mapping.column_mapping().as_dict(),
    )
    return mapping_id


async def _check_agent(conn: AsyncConnection, agent_id: UUID) -> None:
    agent = await agents_table.read_info(conn, agent_id)
    if agent is None:
        raise AgentNotFound("no such agent")
    if agent.status is AgentStatus.REVOKED:
        raise InvalidAgent("the agent is revoked: make the mapping again for another one")


async def _read(conn: AsyncConnection, mapping_id: UUID, *, for_update: bool = False) -> SourceMappingInfo:
    info = await store.read_info(conn, mapping_id, for_update=for_update)
    if info is None:
        raise SourceMappingNotFound("no such source mapping")
    return info


async def _version(conn: AsyncConnection, mapping_id: UUID, version: int) -> MappingVersion:
    found = await store.read_version(conn, mapping_id, version)
    if found is None:
        raise SourceMappingNotFound("the source mapping has no such version")
    return found
