"""Comparing a tenant's list of members with the identity provider (issue #511, ADR-0023): the rules, and when.

The identity provider decides who is a member, whether they are enabled, their roles and their address. The list keeps
what only it knows: its own id of the member, the language, and an open invitation with the roles it promises.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from uuid import UUID

from horizon.core.permissions import TENANT_ADMIN
from horizon.modules.tenancy.domain.members import Member, MemberState, normal_email

SYNC_KIND = "members-sync"  # its rows in core.due_work, one per tenant, and the workflow's type
SYNC_ITEM = "members"
# A tenant's comparison starts at a second of its own in this window, which ends an hour before the planner seats are
# counted (billing's DAILY_AT). The migration that enrolled the first tenants computes the same second.
WINDOW_FROM = time(22, 0)  # UTC
WINDOW = timedelta(hours=4)

MAX_MEMBERS = 10_000  # of a tenant's organization: more are not compared
MAX_CORRECTIONS = 2_000  # in one transaction, which locks each user: PostgreSQL holds 6,400 locks by default
# More losses than both, in one comparison, are taken for a wrong answer until an operator says otherwise.
LOSSES = 10
LOSSES_SHARE = 0.20


@dataclass(frozen=True, slots=True)
class Standing:
    """A member of the tenant's organization as the identity provider has them."""

    user_id: str
    email: str | None
    enabled: bool
    roles: frozenset[str]
    federated: bool = False  # came through the tenant's own identity provider


@dataclass(frozen=True, slots=True)
class Correction:
    """What the list has of a user (None: nothing), and what it should have (None: nothing)."""

    before: Member | None
    after: Member | None

    @property
    def user_id(self) -> str:
        member = self.after or self.before
        assert member is not None
        return member.user_id

    @property
    def loses(self) -> bool:
        """Whether the member goes, is disabled or is left without a role."""
        if self.before is None:
            return False
        if self.after is None:
            return True
        disabled = self.after.state is MemberState.DISABLED and self.before.state is not MemberState.DISABLED
        return disabled or (bool(self.before.roles) and not self.after.roles)

    @property
    def moves(self) -> bool:
        """Whether the member stays on the list with another address."""
        return self.before is not None and self.after is not None and self.before.email != self.after.email


def correction(listed: Member | None, there: Standing | None, new_id: UUID) -> Correction | None:
    """How the list must change for one user; None when it is right. `new_id` is the id of a member it does not have."""
    after = _should_be(listed, there, new_id)
    return None if after == listed else Correction(listed, after)


def _should_be(listed: Member | None, there: Standing | None, new_id: UUID) -> Member | None:
    if there is None:
        return None
    email = _storable(there.email)
    if listed is not None and listed.state is MemberState.INVITED and there.enabled and not there.roles:
        return replace(listed, email=email, federated=there.federated)  # not accepted yet: accepting grants the roles
    return Member(
        id=new_id if listed is None else listed.id,
        user_id=there.user_id,
        email=email,
        locale=None if listed is None else listed.locale,
        roles=there.roles,
        state=MemberState.ACTIVE if there.enabled else MemberState.DISABLED,
        expires_at=None,
        federated=there.federated,
    )


def _storable(email: str | None) -> str | None:
    """The address in the list's form; None for one the list cannot hold, so that one member never stops the rest."""
    try:
        return None if email is None else normal_email(email)
    except ValueError:
        return None


def too_many_losses(listed: Collection[Member], corrections: Collection[Correction]) -> bool:
    """Whether the corrections would leave nobody on a list that had someone, or cost more than `LOSSES` members and
    `LOSSES_SHARE` of the list: then the answer they come from is more likely wrong than true."""
    if not listed:
        return False
    added = sum(each.before is None for each in corrections)
    removed = sum(each.after is None for each in corrections)
    if len(listed) + added - removed == 0:
        return True
    losses = sum(each.loses for each in corrections)
    return losses > LOSSES and losses > LOSSES_SHARE * len(listed)


def loses_its_admins(listed: Mapping[str, Member], corrections: Collection[Correction]) -> bool:
    """Whether the list had an active tenant admin and has none once corrected."""
    after: dict[str, Member | None] = dict(listed)
    after.update({each.user_id: each.after for each in corrections})
    return any(map(_is_admin, listed.values())) and not any(map(_is_admin, after.values()))


def _is_admin(member: Member | None) -> bool:
    return member is not None and member.state is MemberState.ACTIVE and TENANT_ADMIN in member.roles


def next_sync(tenant_id: UUID, after: datetime) -> datetime:
    """The tenant's first comparison strictly after `after`: every day at its own second of the window."""
    # The last 32 bits of an id are random, so tenants are spread evenly.
    own = timedelta(seconds=(tenant_id.int & 0xFFFFFFFF) % int(WINDOW.total_seconds()))
    window = datetime.combine(after.astimezone(UTC).date() - timedelta(days=1), WINDOW_FROM, tzinfo=UTC)
    while window + own <= after:
        window += timedelta(days=1)
    return window + own


def sync_day(due_at: datetime) -> date:
    """The day whose window `due_at` is in, which names the comparison: the window goes past midnight."""
    from_midnight = timedelta(hours=WINDOW_FROM.hour, minutes=WINDOW_FROM.minute)
    return (due_at.astimezone(UTC) - from_midnight).date()
