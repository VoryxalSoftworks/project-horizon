"""A plan version and its lifecycle (05-planning-engine §2).

What a version was made from never changes: its scope, number, name, forecast run, hierarchy versions and, when it was
made from an earlier version, that one. Its state moves only as `MOVES` says. `published`, `superseded` and `frozen`
accept no edit; a change to a published plan is a new version. The database refuses any other move too (migration
5a1c8e3d7b46).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from uuid import UUID

from horizon.modules.planning.domain.demand_types import DemandType
from horizon.modules.planning.domain.errors import PlanVersionWrongState


class PlanStatus(StrEnum):
    DRAFT = "draft"
    IN_REVIEW = "in_review"
    PUBLISHED = "published"
    SUPERSEDED = "superseded"  # another version of the scope was published after it
    FROZEN = "frozen"


class Move(StrEnum):
    """What a caller may ask for. A version is superseded only by the publication of another."""

    SUBMIT = "submit"
    REOPEN = "reopen"
    PUBLISH = "publish"
    FREEZE = "freeze"


MOVES: Mapping[Move, tuple[PlanStatus, PlanStatus]] = MappingProxyType(
    {
        Move.SUBMIT: (PlanStatus.DRAFT, PlanStatus.IN_REVIEW),
        Move.REOPEN: (PlanStatus.IN_REVIEW, PlanStatus.DRAFT),
        Move.PUBLISH: (PlanStatus.IN_REVIEW, PlanStatus.PUBLISHED),
        Move.FREEZE: (PlanStatus.PUBLISHED, PlanStatus.FROZEN),
    }
)


def after(move: Move, status: PlanStatus) -> PlanStatus:
    """The state `move` leads to from `status`. Raises PlanVersionWrongState when it does not start there."""
    start, end = MOVES[move]
    if status is not start:
        raise PlanVersionWrongState(f"the version is {status.value}: {move.value} needs one that is {start.value}")
    return end


@dataclass(frozen=True, slots=True)
class PlanVersion:
    id: UUID
    scope: str
    version: int  # 1, 2, 3… within the tenant and scope
    name: str
    run_id: UUID
    based_on: UUID | None  # the earlier version whose edits it was made with
    hierarchies: Mapping[str, int]  # the version of each hierarchy, by its name
    demand_types: tuple[DemandType, ...] | None  # of its run's series; None while they are not recorded
    status: PlanStatus
    revision: int  # grows with each move, so a state the version comes back to is another revision
    created_at: datetime
    created_by: str
    submitted_at: datetime | None  # the last time, when it was sent back to draft since
    submitted_by: str | None
    published_at: datetime | None
    published_by: str | None
    freezes_at: datetime | None  # when it was due to freeze by itself; None before it is published
    superseded_at: datetime | None
    frozen_at: datetime | None
    frozen_by: str | None

    @property
    def tag(self) -> str:
        """The version as an `ETag`, without quotes."""
        return str(self.revision)
