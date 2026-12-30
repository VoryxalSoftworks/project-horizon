"""The row of `core.due_work` that has the owners of a demand review told of its deadline (issue #45)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.deadlines import first_look
from horizon.core.schedules import put_due

REVIEW_KIND = "demand-review-deadline"  # its item is the plan version


async def put_review_reminder(
    connection: AsyncConnection, tenant_id: UUID, plan_version_id: UUID, due_at: datetime
) -> None:
    """In the transaction that sets the deadline or starts a round. The row goes by itself once the plan is no draft."""
    look_at = first_look(due_at, datetime.now(UTC))
    await put_due(connection, tenant_id, REVIEW_KIND, str(plan_version_id), look_at)
