"""Certifying a tenant's erasure (ADR-0028), at least 7 days after something was last found: longer than the lake keeps
old versions and a workflow can live. Every store is looked at once more, and the certificate exists only if none has
anything."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.tenancy.application.erasure import (
    ErasedStore,
    TenantWorkflows,
    nothing_held,
    tenant_state,
    the_closing,
)
from horizon.modules.tenancy.domain.certificate import Facts, certificate, in_portuguese
from horizon.modules.tenancy.domain.errors import ErasureRefused
from horizon.modules.tenancy.infrastructure import erasures_table

ERASED_RECORDS_KIND = "erased-records"  # the due work that `tenancy.certify_erasure` writes


class CertificateStore(Protocol):
    """Where certificates are locked, each under its hash."""

    async def keep(self, tenant_id: UUID, sha256: str, body: bytes) -> None: ...

    async def read(self, tenant_id: UUID, sha256: str) -> bytes: ...


@dataclass(frozen=True, slots=True)
class Certificate:
    body: bytes
    sha256: str  # of `body`; the audit log and the database keep it

    @property
    def for_the_customer(self) -> str:
        return in_portuguese(self.body, self.sha256)


async def certify_tenant(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    slug: str,
    reference: str,
    actor: Actor,
    stores: Sequence[ErasedStore],
    workflows: TenantWorkflows,
    certificates: CertificateStore,
) -> Certificate:
    """Issue the certificate of the context's tenant, or give again the one that was issued. Raises TenantNotFound, or
    ErasureRefused with what is still missing. The document is locked before the database keeps its hash, and only then
    counts: the same command, after one that stopped in between, makes another."""
    tenant, closing, erasure = await tenant_state(unit_of_work, context)
    if erasure is not None and erasure.certified_at is not None:
        issued = await _issued(context, erasure.certificate_sha256 or "", slug, reference, certificates)
        for store in stores:  # what a command that stopped right after the commit left
            await store.forget()
        return issued
    closing = the_closing(tenant, closing, slug, reference)
    await nothing_held(stores, workflows)
    if traces := [each for store in stores for each in await store.traces()]:
        raise ErasureRefused("; ".join(traces))

    async with unit_of_work.transaction(context) as connection:
        found = await erasures_table.certificate_facts(connection, clock=datetime.now(UTC))
        erasure = await erasures_table.select_erasure(connection, context.tenant_id)
        assert erasure is not None and erasure.erased_at is not None, "the database refuses otherwise"
        body = certificate(tenant, closing, erasure, Facts.of(found), issued_at=datetime.now(UTC))
        issued = Certificate(body, hashlib.sha256(body).hexdigest())
        await certificates.keep(context.tenant_id, issued.sha256, body)
        await erasures_table.certify(connection, issued.sha256, clock=datetime.now(UTC))
        await record(
            connection,
            context.tenant_id,
            actor,
            "tenant.erasure_certified",
            target=("tenant", context.tenant_id),
            details={"sha256": issued.sha256, "closing_id": str(closing.id)},
        )
    for store in stores:
        await store.forget()
    return issued


async def _issued(
    context: TenantContext, sha256: str, slug: str, reference: str, certificates: CertificateStore
) -> Certificate:
    body = await certificates.read(context.tenant_id, sha256)
    found = Certificate(body, hashlib.sha256(body).hexdigest())
    if found.sha256 != sha256:
        raise ErasureRefused("the locked certificate is not the one that was issued: treat it as tampering")
    named = json.loads(body)
    if (named["tenant"]["slug"], named["closing"]["reference"]) != (slug, reference):
        raise ErasureRefused("the slug and the reference are not both this tenant's")
    return found


async def expire_erased_records(unit_of_work: UnitOfWork, context: TenantContext, now: datetime) -> datetime | None:
    """The scheduler's starter for the `erased-records` row of an erased tenant: delete what is past its 5 years, and
    say when to look again, a month later, or None once nothing is left. It starts no workflow: a workflow's payload
    needs the tenant's key, which is gone."""
    async with unit_of_work.transaction(context) as connection:
        over = await erasures_table.expire(connection, clock=now)
    if over:
        return None
    first = now.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (first + timedelta(days=32)).replace(day=1)
