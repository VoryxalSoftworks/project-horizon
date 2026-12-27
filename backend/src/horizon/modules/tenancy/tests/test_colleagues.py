"""What a member may do, as the mentions of a comment ask it (issue #108)."""

from __future__ import annotations

from uuid import UUID

import pytest

from horizon.core.permissions import Permission
from horizon.modules.tenancy.application.colleagues import can
from horizon.modules.tenancy.domain.members import Member, MemberState


@pytest.mark.parametrize(
    ("roles", "state", "sees"),
    [
        ({"viewer"}, MemberState.ACTIVE, True),
        ({"viewer"}, MemberState.INVITED, False),  # no role until they accept
        ({"demand-planner"}, MemberState.DISABLED, False),
        (set(), MemberState.ACTIVE, False),
        ({"a role of another day"}, MemberState.ACTIVE, False),
    ],
)
def test_only_an_active_member_with_the_permission_can(roles: set[str], state: MemberState, sees: bool) -> None:
    member = Member(UUID(int=1), "ana", "ana@example.test", None, frozenset(roles), state, None)
    assert can(member, Permission.DATA_READ) is sees
