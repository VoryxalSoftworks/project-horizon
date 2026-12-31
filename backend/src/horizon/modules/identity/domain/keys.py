"""API keys of a tenant (issue #399, ADR-0024). Pure: no I/O. How a key proves itself: `horizon.core.http.api_keys`."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from horizon.core.errors import HorizonError
from horizon.core.permissions import Permission

MAX_NAME = 128
MAX_DAYS = 365
MAX_ACTIVE = 20  # keys of a tenant that are neither expired nor revoked
# What a key may hold. Nothing that manages users, keys, billing or settings: a leaked key cannot make another, or
# widen itself. The table's check repeats the list.
GRANTABLE = frozenset({Permission.DATA_READ, Permission.DATA_INGEST, Permission.FORECAST_RUNS_START})
# The one exception (ADR-0033): the key of the tenant's own directory, which provisions its people. It holds this
# permission and no other, and only who manages both the users and their sign-in makes one.
PROVISIONING = frozenset({Permission.SCIM_PROVISION})
MAKES_PROVISIONING = frozenset({Permission.USERS_MANAGE, Permission.SSO_MANAGE})
MAX_PROVISIONING = 2  # that work at a time: one replaces the other without a gap
SOON = timedelta(days=30)


@dataclass(frozen=True, slots=True)
class KeyInfo:
    """A key as its tenant's admins see it: never the secret, nor its hash."""

    id: UUID
    name: str
    permissions: frozenset[Permission]
    created_by: str  # the maker's id in the identity provider
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None
    last_used_at: datetime | None = None  # kept for a provisioning key only


@dataclass(frozen=True, slots=True)
class ProvisioningKeys:
    """The keys of the tenant's directory: those that work, the newest first, and the last one that ended when none
    does."""

    working: tuple[KeyInfo, ...]
    last_ended: KeyInfo | None
    last_called_at: datetime | None


@dataclass(frozen=True, slots=True)
class NewKey:
    """What making a key returns, once: the text is not stored and cannot be read again."""

    info: KeyInfo
    text: str = field(repr=False)


class IdentityError(HorizonError):
    """Base of the identity module's errors; subclasses set a stable `code`."""

    code = "identity_error"
    status = 400
    title = "Identity request rejected"


class InvalidApiKey(IdentityError):
    code = "invalid_api_key"
    status = 422
    title = "Invalid API key"


class ApiKeyNotFound(IdentityError):
    code = "api_key_not_found"
    status = 404
    title = "API key not found"


class ApiKeyLimitReached(IdentityError):
    code = "api_key_limit_reached"
    status = 409
    title = "API key limit reached"


def ends_soon(key: KeyInfo, now: datetime) -> bool:
    return key.expires_at - now <= SOON


def check_name(name: str) -> str:
    name = name.strip()
    if not 1 <= len(name) <= MAX_NAME:
        raise InvalidApiKey(f"a key's name has 1 to {MAX_NAME} characters")
    return name


def check_days(days: int) -> int:
    if not 1 <= days <= MAX_DAYS:
        raise InvalidApiKey(f"a key lasts from 1 to {MAX_DAYS} days")
    return days


def check_permissions(asked: Iterable[Permission], held: frozenset[Permission]) -> frozenset[Permission]:
    """The permissions a key gets: some, only grantable ones, and only ones its maker holds."""
    permissions = frozenset(asked)
    if not permissions:
        raise InvalidApiKey("a key holds at least one permission")
    if Permission.SCIM_PROVISION in permissions:
        if permissions != PROVISIONING:
            raise InvalidApiKey(f"{Permission.SCIM_PROVISION} goes alone in a key")
        if not held >= MAKES_PROVISIONING:
            raise InvalidApiKey(f"a provisioning key takes {', '.join(sorted(MAKES_PROVISIONING))} to make")
        return permissions
    if not permissions <= GRANTABLE:
        raise InvalidApiKey(f"a key may hold only {', '.join(sorted(GRANTABLE))}")
    if not permissions <= held:
        raise InvalidApiKey("a key may hold only permissions its maker holds")
    return permissions
