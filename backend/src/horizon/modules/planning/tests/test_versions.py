"""The lifecycle of a plan version (05-planning-engine §2), without a database."""

import pytest

from horizon.modules.planning.domain.errors import PlanVersionWrongState
from horizon.modules.planning.domain.versions import MOVES, Move, PlanStatus, after

LIFECYCLE = {
    (PlanStatus.DRAFT, Move.SUBMIT): PlanStatus.IN_REVIEW,
    (PlanStatus.IN_REVIEW, Move.REOPEN): PlanStatus.DRAFT,
    (PlanStatus.IN_REVIEW, Move.PUBLISH): PlanStatus.PUBLISHED,
    (PlanStatus.PUBLISHED, Move.FREEZE): PlanStatus.FROZEN,
}


@pytest.mark.parametrize("status", PlanStatus)
@pytest.mark.parametrize("move", Move)
def test_a_move_starts_only_from_its_state(status: PlanStatus, move: Move) -> None:
    if (status, move) in LIFECYCLE:
        assert after(move, status) is LIFECYCLE[status, move]
    else:
        with pytest.raises(PlanVersionWrongState):
            after(move, status)


def test_no_move_leaves_a_superseded_or_frozen_version() -> None:
    assert {start for start, _ in MOVES.values()}.isdisjoint({PlanStatus.SUPERSEDED, PlanStatus.FROZEN})
