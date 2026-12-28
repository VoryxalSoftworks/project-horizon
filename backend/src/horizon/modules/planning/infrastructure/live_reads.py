"""Where many plan versions are at once (issue #109). Runs inside a tenant transaction."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy import RowMapping, func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.planning.domain.edits import EditStatus
from horizon.modules.planning.infrastructure.adjustments_table import adjustments
from horizon.modules.planning.infrastructure.versions_table import plan_versions


async def read_live(connection: AsyncConnection, ids: Collection[UUID]) -> Sequence[RowMapping]:
    """`id`, `status`, `revision`, `last` (the newest `seq`, or 0) and `waiting` (the first that is pending) of each
    version. Two lookups in an index for each, however many edits it has."""
    of_version = (
        adjustments.c.tenant_id == plan_versions.c.tenant_id,
        adjustments.c.plan_version_id == plan_versions.c.id,
    )
    last = select(func.max(adjustments.c.seq)).where(*of_version).scalar_subquery()
    waiting = (
        select(func.min(adjustments.c.seq))
        .where(*of_version, adjustments.c.status == EditStatus.PENDING.value)
        .scalar_subquery()
    )
    query = select(
        plan_versions.c.id,
        plan_versions.c.status,
        plan_versions.c.revision,
        func.coalesce(last, 0).label("last"),
        waiting.label("waiting"),
    ).where(plan_versions.c.id.in_(ids))
    return (await connection.execute(query)).mappings().all()
