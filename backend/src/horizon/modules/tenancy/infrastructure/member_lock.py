"""Locks held until the transaction ends: on one user, on one address before it has a user, on a tenant's admins, and on
a tenant's connection to its identity provider.

A wait ends with the connection's `statement_timeout`, before any change, as `IdentityProviderUnavailable`: the change
that holds the lock is waiting for the identity provider, and the same call works once it ends.

A transaction takes them in this order, and only then writes rows: the connection, the address, the user, the tenant's
admins."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.tenancy.domain.errors import IdentityProviderUnavailable

_QUERY_CANCELED = "57014"  # what `statement_timeout` ends a statement with


async def lock_user(connection: AsyncConnection, user_id: UUID, *, idle_seconds: int) -> None:
    """Wait for, then hold, the lock on `user_id`: changes to one user's roles run one at a time. The transaction may
    then sit idle for `idle_seconds` before the server ends it, and the lock with it."""
    await _lock(connection, f"tenancy.user_roles:{user_id}", idle_seconds)


async def lock_email(connection: AsyncConnection, email: str, *, idle_seconds: int) -> None:
    """As `lock_user`, for an address: two tenants inviting it at once do so one after the other."""
    await _lock(connection, f"tenancy.invited:{email}", idle_seconds)


async def lock_admins(connection: AsyncConnection, tenant_id: UUID, *, idle_seconds: int) -> None:
    """As `lock_user`, for who the tenant's admins are: changes that can cost it one run one at a time. The last lock a
    transaction takes: its holder waits for no other."""
    await _lock(connection, f"tenancy.admins:{tenant_id}", idle_seconds)


async def lock_sso(connection: AsyncConnection, tenant_id: UUID, *, idle_seconds: int) -> None:
    """As `lock_user`, for the tenant's connection to its identity provider. Taken before any other."""
    await _lock(connection, f"tenancy.sso:{tenant_id}", idle_seconds)


async def lock_sso_request(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Requests about the tenant's domains and connection are decided one after the other. Not the worker's lock: that
    one is held while Keycloak answers."""
    await _lock(connection, f"tenancy.sso_request:{tenant_id}", 30)


async def _lock(connection: AsyncConnection, key: str, idle_seconds: int) -> None:
    await connection.execute(
        text("SELECT set_config('idle_in_transaction_session_timeout', :idle, true)"), {"idle": f"{idle_seconds}s"}
    )
    try:
        await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) != _QUERY_CANCELED:
            raise
        raise IdentityProviderUnavailable("another change of the tenant's members is still being made") from error
