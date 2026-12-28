"""The rules of comparing the list of members with the identity provider (issue #511)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from horizon.core.ids import uuid7
from horizon.modules.tenancy.domain.members import Member, MemberState
from horizon.modules.tenancy.domain.members_sync import (
    WINDOW,
    WINDOW_FROM,
    Correction,
    Standing,
    correction,
    loses_its_admins,
    next_sync,
    sync_day,
    too_many_losses,
)

NEW = uuid4()
VIEWER = frozenset({"viewer"})
PLANNER = frozenset({"demand-planner"})
NOW = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)


def member(state: MemberState = MemberState.ACTIVE, roles: frozenset[str] = PLANNER, email: str = "a@b.test") -> Member:
    expires = NOW + timedelta(days=1) if state is MemberState.INVITED else None
    return Member(uuid4(), str(uuid4()), email, "en", roles, state, expires)


def there(of: Member, *, enabled: bool = True, roles: frozenset[str] = PLANNER, email: str | None = None) -> Standing:
    return Standing(of.user_id, email or of.email, enabled, roles)


def test_who_came_through_the_provider_is_marked_and_loses_nothing() -> None:
    listed = member()
    found = correction(listed, replace(there(listed), federated=True), NEW)
    assert found is not None and found.after == replace(listed, federated=True)
    assert not found.loses and not found.moves


def test_a_member_who_is_right_needs_nothing() -> None:
    listed = member()
    assert correction(listed, there(listed), NEW) is None
    assert correction(None, None, NEW) is None


def test_the_identity_provider_decides_and_the_list_keeps_its_own() -> None:
    listed = member()
    found = correction(listed, there(listed, enabled=False, roles=VIEWER, email="new@b.test"), NEW)
    assert found is not None and found.after is not None
    assert (found.after.id, found.after.locale) == (listed.id, "en")
    assert (found.after.state, found.after.roles) == (MemberState.DISABLED, VIEWER)
    assert found.moves and found.after.email == "new@b.test"


@pytest.mark.parametrize("email", ["not an address", "x" * 300 + "@b.test"])
def test_an_address_the_list_cannot_hold_is_left_out(email: str) -> None:
    found = correction(None, Standing("u", email, True, PLANNER), NEW)
    assert found is not None and found.after is not None and found.after.email is None


def test_an_open_invitation_stays_until_the_member_has_a_role_or_is_disabled() -> None:
    invited = member(MemberState.INVITED)
    assert correction(invited, there(invited, roles=frozenset()), NEW) is None
    given = correction(invited, there(invited, roles=VIEWER), NEW)
    assert given is not None and given.after is not None
    assert (given.after.state, given.after.roles, given.after.expires_at) == (MemberState.ACTIVE, VIEWER, None)
    disabled = correction(invited, there(invited, enabled=False, roles=frozenset()), NEW)
    assert disabled is not None and disabled.after is not None and disabled.after.state is MemberState.DISABLED
    gone = correction(invited, None, NEW)
    assert gone is not None and gone.after is None


def losing(members: list[Member], how: str) -> list[Correction]:
    if how == "removed":
        return [Correction(each, None) for each in members]
    if how == "disabled":
        return [Correction(each, replace(each, state=MemberState.DISABLED)) for each in members]
    return [Correction(each, replace(each, roles=frozenset())) for each in members]


@pytest.mark.parametrize("how", ["removed", "disabled", "roles"])
def test_too_many_losses_are_more_than_ten_and_more_than_a_fifth(how: str) -> None:
    fifty, hundred = [member() for _ in range(50)], [member() for _ in range(100)]
    assert not too_many_losses(fifty, losing(fifty[:10], how))
    assert too_many_losses(fifty, losing(fifty[:11], how))
    assert not too_many_losses(hundred, losing(hundred[:20], how))
    assert too_many_losses(hundred, losing(hundred[:21], how))


def test_a_list_is_never_emptied() -> None:
    one = [member()]
    assert too_many_losses(one, losing(one, "removed"))
    assert not too_many_losses(one, [*losing(one, "removed"), Correction(None, member())])
    assert not too_many_losses([], [Correction(None, member())])


def test_losing_the_last_admin_is_seen() -> None:
    admins = [member(roles=frozenset({"tenant-admin"})) for _ in range(2)]
    listed = {each.user_id: each for each in [*admins, member()]}
    assert not loses_its_admins(listed, losing(admins[:1], "removed"))
    assert loses_its_admins(listed, losing(admins, "disabled"))
    assert not loses_its_admins({}, [])  # a new tenant has none yet


def test_tenants_are_spread_over_the_window() -> None:
    opens = datetime.combine(NOW.date(), WINDOW_FROM, tzinfo=UTC)
    starts = [next_sync(uuid7(), NOW) for _ in range(2_000)]
    assert all(opens <= each < opens + WINDOW for each in starts)
    busiest = max(sum(minute == (each - opens) // timedelta(minutes=10) for each in starts) for minute in range(24))
    assert busiest < 2 * len(starts) / 24
    assert opens + WINDOW == datetime(2026, 12, 28, 2, 0, tzinfo=UTC)  # an hour before the seats are counted


def test_a_tenant_is_compared_once_a_day_at_its_own_time() -> None:
    tenant = UUID(int=3 * 3600)  # 01:00, after midnight
    first = next_sync(tenant, NOW)
    assert first == datetime(2026, 12, 28, 1, 0, tzinfo=UTC)
    assert next_sync(tenant, first - timedelta(seconds=1)) == first
    assert next_sync(tenant, first) == first + timedelta(days=1)
    assert [sync_day(first), sync_day(first + timedelta(days=1))] == [date(2026, 12, 27), date(2026, 12, 28)]
