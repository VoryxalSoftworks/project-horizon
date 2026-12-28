"""A tenant's members and the changes a tenant admin asks for (issue #77, ADR-0023)."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID

INVITATION_TTL = timedelta(days=3)  # how long the mailed link works, and how long the invitation can be accepted
CHANGE_BUDGET = timedelta(hours=1)  # the longest a change runs; past it, its workflow is gone
CHANGE_LOST = "change_lost"
EMAIL = r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]{1,63}(\.[A-Za-z0-9-]{1,63})+"


class MemberState(StrEnum):
    INVITED = "invited"  # has an account and no role until they accept
    ACTIVE = "active"
    DISABLED = "disabled"  # an operator deactivated the user


class ChangeKind(StrEnum):
    INVITE = "invite"
    ACCEPT = "accept"
    ROLES = "roles"
    REMOVE = "remove"


class ChangeStatus(StrEnum):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class Member:
    id: UUID
    user_id: str  # the identity provider's subject
    email: str | None
    locale: str | None
    roles: frozenset[str]  # an invited member's: the ones accepting grants
    state: MemberState
    expires_at: datetime | None  # an invitation's
    federated: bool = False  # came through the tenant's own identity provider, as of the last comparison

    @property
    def tag(self) -> str:
        """Names what a role change replaces: the roles and the state."""
        content = [str(self.id), self.user_id, sorted(self.roles), self.state.value]
        return hashlib.sha256(json.dumps(content).encode()).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class MemberChange:
    id: UUID
    member_id: UUID
    kind: ChangeKind
    requested_by: str  # the subject of the user who asked
    created_at: datetime
    status: ChangeStatus = ChangeStatus.RUNNING
    error_code: str | None = None
    email: str | None = None  # an invitation's, until it is done
    locale: str | None = None
    roles: frozenset[str] = frozenset()
    roles_before: frozenset[str] = frozenset()  # what a role change was made from
    invited_member: UUID | None = None  # an invitation's, once it is written: what is left is its mail

    def outcome(self, now: datetime) -> tuple[ChangeStatus, str | None]:
        """The status and the error to show: a change still running after its budget lost its workflow."""
        if self.status is ChangeStatus.RUNNING and now - self.created_at > CHANGE_BUDGET:
            return ChangeStatus.FAILED, CHANGE_LOST
        return self.status, self.error_code


@dataclass(frozen=True, slots=True)
class MailContact:
    """Where a member's mail goes, and the language they were invited in."""

    email: str
    locale: str | None


def normal_email(email: str) -> str:
    """The form the identity provider keeps an address in. Raises `ValueError` for one that is no address."""
    if len(email) > 254 or re.fullmatch(EMAIL, email) is None:
        raise ValueError("not an e-mail address")
    return email.lower()
