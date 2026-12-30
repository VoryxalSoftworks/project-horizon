"""The live topic of a plan version, `plan_version:<id>` (issue #109, 05-planning-engine §5.3), and what the routes that
change one declare: `TELL`."""

from __future__ import annotations

from collections.abc import AsyncIterator, Collection, Mapping
from datetime import date
from typing import Any
from uuid import UUID

from fastapi import Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from horizon.core.http.identity import Identity
from horizon.core.live import LiveHub, TopicState
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.planning.application import live as service

KIND = "plan_version"


class _Node(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hierarchy: str = Field(max_length=32)
    level: int = Field(ge=1, le=100)
    code: str | None = Field(max_length=255)


class _Place(BaseModel):
    """A row of the grid by its path, and one of its periods; without it, the whole row."""

    model_config = ConfigDict(extra="forbid")

    path: list[_Node] = Field(max_length=32)
    start: date | None = None


class PlanTopic:
    kind = KIND
    permission = Permission.DATA_READ

    def place(self, sent: object) -> dict[str, Any]:
        return _Place.model_validate(sent).model_dump(mode="json")  # its error is a ValueError

    async def read(self, work: UnitOfWork, context: TenantContext, ids: Collection[UUID]) -> Mapping[UUID, TopicState]:
        return {
            id_: TopicState(
                order=(one.revision, one.seq, one.settled),
                payload={
                    "seq": one.seq,
                    "settled": one.settled,
                    "status": one.status.value,
                    "reviewed_at": None if one.reviewed_at is None else one.reviewed_at.isoformat(),
                },
                moving=one.settled < one.seq,
            )
            for id_, one in (await service.read_live(work, context, ids)).items()
        }

    async def emails(self, work: UnitOfWork, context: TenantContext, users: Collection[str]) -> Mapping[str, str]:
        return await service.read_emails(work, context, users)


def tell_plan(request: Request, context: TenantContext, plan_version_id: UUID) -> None:
    """Have those who have the plan version open read it again."""
    hub = getattr(request.app.state, "live", None)
    if isinstance(hub, LiveHub):
        hub.changed(context, KIND, plan_version_id)


async def _tell(plan_version_id: UUID, request: Request, identity: Identity) -> AsyncIterator[None]:
    """Once the route has ended, so after its commit. Also when it was refused: the edit can be made and only its
    workflow not started, and a hint without a change costs one read."""
    try:
        yield
    finally:
        tell_plan(request, identity.tenant, plan_version_id)


TELL = Depends(_tell)
