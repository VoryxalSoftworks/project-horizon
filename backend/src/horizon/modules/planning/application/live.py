"""How plan versions are now, for whoever has them open (issue #109)."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.planning.domain.versions import PlanStatus
from horizon.modules.planning.infrastructure import live_reads
from horizon.modules.tenancy import api as tenancy


@dataclass(frozen=True, slots=True)
class LivePlan:
    status: PlanStatus
    revision: int
    seq: int  # of its newest edit
    settled: int  # every edit up to this one has ended
    reviewed_at: datetime | None  # when its demand review was set or signed last


async def read_live(work: UnitOfWork, context: TenantContext, ids: Collection[UUID]) -> dict[UUID, LivePlan]:
    """The plan versions that the tenant has. One query, whatever their number."""
    async with work.transaction(context) as connection:
        rows = await live_reads.read_live(connection, ids)
    return {
        row["id"]: LivePlan(
            status=PlanStatus(row["status"]),
            revision=row["revision"],
            seq=row["last"],
            settled=row["last"] if row["waiting"] is None else row["waiting"] - 1,
            reviewed_at=row["reviewed_at"],
        )
        for row in rows
    }


async def read_emails(work: UnitOfWork, context: TenantContext, users: Collection[str]) -> dict[str, str]:
    """The addresses of the tenant's members among these users."""
    async with work.transaction(context) as connection:
        found = await tenancy.read_colleagues(connection, users)
    return {user: member.email for user, member in found.items() if member.email is not None}
