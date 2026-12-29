"""Making, listing and revoking a tenant's API keys, and finding the record a request's key is checked against."""

from __future__ import annotations

from collections.abc import Iterable
from uuid import UUID

from horizon.core.http.api_keys import ApiKey, KeyRecord
from horizon.core.http.pagination import PageParams
from horizon.core.ids import uuid7
from horizon.core.permissions import Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor, record
from horizon.modules.identity.domain.keys import (
    MAX_ACTIVE,
    MAX_PROVISIONING,
    PROVISIONING,
    ApiKeyLimitReached,
    ApiKeyNotFound,
    KeyInfo,
    NewKey,
    check_days,
    check_name,
    check_permissions,
)
from horizon.modules.identity.infrastructure import keys_table

TARGET = "api_key"  # the audit target's type


async def create_key(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    *,
    name: str,
    permissions: Iterable[Permission],
    days: int,
    held: frozenset[Permission],
    actor: Actor,
) -> NewKey:
    """Make a key for the context's tenant and return its text, this once. `held` are the maker's permissions.
    Raises InvalidApiKey or ApiKeyLimitReached."""
    name, days, granted = check_name(name), check_days(days), check_permissions(permissions, held)
    key = ApiKey.new(context.tenant_id, uuid7())
    async with unit_of_work.transaction(context) as connection:
        await keys_table.lock_keys(connection, context.tenant_id)
        if await keys_table.count_active(connection) >= MAX_ACTIVE:
            raise ApiKeyLimitReached(f"a tenant has at most {MAX_ACTIVE} working keys: revoke one first")
        if granted == PROVISIONING and await keys_table.count_active(connection, holding=granted) >= MAX_PROVISIONING:
            raise ApiKeyLimitReached(f"at most {MAX_PROVISIONING} provisioning keys work at a time: revoke one first")
        info = await keys_table.insert_key(
            connection,
            context.tenant_id,
            key.id,
            name=name,
            secret_sha256=key.secret_sha256,
            permissions=granted,
            created_by=actor.id,
            days=days,
        )
        details = {"permissions": " ".join(sorted(granted)), "expires_at": info.expires_at.isoformat()}
        await record(connection, context.tenant_id, actor, "api_key.created", target=(TARGET, key.id), details=details)
    return NewKey(info, str(key))


async def list_keys(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[list[KeyInfo], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await keys_table.list_keys(connection, page)


async def revoke_key(unit_of_work: UnitOfWork, context: TenantContext, key_id: UUID, *, actor: Actor) -> None:
    """End the key. Revoking it again changes nothing and records nothing. Raises ApiKeyNotFound."""
    async with unit_of_work.transaction(context) as connection:
        revoked = await keys_table.revoke_key(connection, key_id)
        if revoked is None:
            raise ApiKeyNotFound("no API key has this id")
        if revoked:
            await record(connection, context.tenant_id, actor, "api_key.revoked", target=(TARGET, key_id))


async def find_key(unit_of_work: UnitOfWork, context: TenantContext, key_id: UUID) -> KeyRecord | None:
    """The record of the context's tenant's key, for `horizon.core.http.api_keys.ApiKeyVerifier`."""
    async with unit_of_work.transaction(context) as connection:
        return await keys_table.find_record(connection, key_id)
