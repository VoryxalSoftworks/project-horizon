"""The `identity.api_keys` table (migration 20261223_1500_api_keys). A tenant table under forced RLS: a transaction
sees only the keys of the tenant it is bound to."""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import (
    Column,
    DateTime,
    LargeBinary,
    MetaData,
    RowMapping,
    SmallInteger,
    Table,
    Text,
    Uuid,
    func,
    insert,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.api_keys import KeyRecord
from horizon.core.http.pagination import PageParams, paginate
from horizon.core.permissions import Permission
from horizon.core.tenant_status import is_active
from horizon.modules.identity.domain.key_reminders import EndingKey
from horizon.modules.identity.domain.keys import PROVISIONING, KeyInfo, ProvisioningKeys

api_keys = Table(
    "api_keys",
    MetaData(schema="identity"),
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("name", Text, nullable=False),
    Column("secret_sha256", LargeBinary, nullable=False),
    Column("permissions", ARRAY(Text), nullable=False),
    Column("created_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
    Column("last_used_at", DateTime(timezone=True)),
    Column("reminded_days", SmallInteger),
)
_INFO = [column for column in api_keys.c if column.name not in ("secret_sha256", "reminded_days")]
_ACTIVE = (api_keys.c.revoked_at.is_(None)) & (api_keys.c.expires_at > func.now())
_PROVISIONING = api_keys.c.permissions == sorted(PROVISIONING)
USED_EVERY = timedelta(minutes=1)  # how often a call of the directory is written, at most
USE_WAIT = "500ms"  # for a locked row: less than the request waits (`USE_SECONDS`), so the connection is kept


async def lock_keys(connection: AsyncConnection, tenant_id: UUID) -> None:
    """One key is made at a time per tenant, so the count of active keys holds."""
    key = f"identity.api_keys:{tenant_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def count_active(connection: AsyncConnection, *, holding: frozenset[Permission] = frozenset()) -> int:
    """The working keys that hold at least these permissions."""
    active = _ACTIVE
    if holding:
        active &= api_keys.c.permissions.contains(sorted(holding))
    return int((await connection.execute(select(func.count()).select_from(api_keys).where(active))).scalar_one())


async def insert_key(
    connection: AsyncConnection,
    tenant_id: UUID,
    key_id: UUID,
    *,
    name: str,
    secret_sha256: bytes,
    permissions: frozenset[Permission],
    created_by: str,
    days: int,
) -> KeyInfo:
    row = await connection.execute(
        insert(api_keys)
        .values(
            tenant_id=tenant_id,
            id=key_id,
            name=name,
            secret_sha256=secret_sha256,
            permissions=sorted(permissions),
            created_by=created_by,
            created_at=func.now(),
            expires_at=func.now() + func.make_interval(0, 0, 0, days),
        )
        .returning(*_INFO)
    )
    return _info(row.mappings().one())


async def list_keys(connection: AsyncConnection, page: PageParams) -> tuple[list[KeyInfo], str | None]:
    """The newest first: ids are UUIDv7."""
    rows, cursor = await paginate(
        connection, select(*_INFO), [api_keys.c.id], page, query_id="api-keys", descending=True
    )
    return [_info(row._mapping) for row in rows], cursor


async def revoke_key(connection: AsyncConnection, key_id: UUID) -> bool | None:
    """Whether this call revoked the key: False when it was revoked before, None when there is no such key."""
    mine = api_keys.c.id == key_id
    revoked = await connection.execute(
        update(api_keys).where(mine, api_keys.c.revoked_at.is_(None)).values(revoked_at=func.now())
    )
    if revoked.rowcount:
        return True
    return False if (await connection.execute(select(api_keys.c.id).where(mine))).first() is not None else None


async def find_record(connection: AsyncConnection, key_id: UUID) -> KeyRecord | None:
    """What accepting the key takes. None too while its tenant is not active (being closed, ADR-0026)."""
    query = select(api_keys).where(api_keys.c.id == key_id, is_active(api_keys.c.tenant_id))
    row = (await connection.execute(query)).mappings().first()
    if row is None:
        return None
    return KeyRecord(row["secret_sha256"], _permissions(row), row["expires_at"], row["revoked_at"] is not None)


async def read_provisioning(connection: AsyncConnection) -> ProvisioningKeys:
    mine = select(*_INFO).where(_PROVISIONING)
    working = await connection.execute(mine.where(_ACTIVE).order_by(api_keys.c.id.desc()))
    keys = tuple(_info(row) for row in working.mappings())
    ended = None
    if not keys:
        end = func.least(api_keys.c.revoked_at, api_keys.c.expires_at)  # `least` passes over a null
        ended = (await connection.execute(mine.order_by(end.desc()).limit(1))).mappings().first()
    called = select(func.max(api_keys.c.last_used_at)).where(_PROVISIONING)
    last_called_at: datetime | None = (await connection.execute(called)).scalar_one()
    return ProvisioningKeys(keys, None if ended is None else _info(ended), last_called_at)


async def is_provisioning(connection: AsyncConnection, key_id: UUID) -> bool:
    found = await connection.execute(select(api_keys.c.id).where(api_keys.c.id == key_id, _PROVISIONING))
    return found.first() is not None


async def record_use(connection: AsyncConnection, key_id: UUID) -> None:
    """The directory called with this key. Written once in `USED_EVERY`, whatever the number of calls and processes."""
    await connection.execute(text("SELECT set_config('lock_timeout', :wait, true)"), {"wait": USE_WAIT})
    used = api_keys.c.last_used_at
    await connection.execute(
        update(api_keys)
        .where(api_keys.c.id == key_id, _PROVISIONING, or_(used.is_(None), used < func.now() - USED_EVERY))
        .values(last_used_at=func.now())
    )


async def lock_ending(connection: AsyncConnection) -> list[EndingKey]:
    """The provisioning keys that are not revoked, locked until the transaction ends."""
    query = select(api_keys).where(_PROVISIONING, _ACTIVE).order_by(api_keys.c.id).with_for_update()
    return [
        EndingKey(row.id, row.created_at, row.expires_at, row.last_used_at, row.reminded_days)
        for row in await connection.execute(query)
    ]


async def set_reminded(connection: AsyncConnection, key_id: UUID, days: int) -> None:
    await connection.execute(update(api_keys).where(api_keys.c.id == key_id).values(reminded_days=days))


def _permissions(row: RowMapping) -> frozenset[Permission]:
    return frozenset(Permission(name) for name in row["permissions"])


def _info(row: RowMapping) -> KeyInfo:
    return KeyInfo(
        id=row["id"],
        name=row["name"],
        permissions=_permissions(row),
        created_by=row["created_by"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        revoked_at=row["revoked_at"],
        last_used_at=row["last_used_at"],
    )
