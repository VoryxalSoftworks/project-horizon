"""Copying the hashes of a support access's keys to ClickHouse (issue #596, ADR-0034).

PostgreSQL makes the keys and tells this side their hashes only, so nothing here can open a number. ClickHouse shows
rows to whoever brings a key whose hash it has, for that hash's tenant, thing and seconds."""

from __future__ import annotations

import json
from uuid import UUID

from horizon.core.clickhouse import ClickHouse, Credentials
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.tenancy.infrastructure import support_table as table


class SupportLoginMissing(Exception):
    """The migration job has not made ClickHouse's users of support access."""


async def copy_key_hashes(
    unit_of_work: UnitOfWork, clickhouse: ClickHouse, context: TenantContext, access_id: UUID
) -> int:
    """Copy the hashes of every key that the access will have, and return how many. None when it is not open any more,
    or was approved for a list without numbers. In one insert, so all are there or none. A repeat adds the same rows
    again, which change nothing. Raises `SupportLoginMissing`, or `ClickHouseError`."""
    async with unit_of_work.transaction(context) as connection:
        hashes = await table.key_hashes(connection, access_id)
        login = await table.writer_login(connection)
    if not hashes:
        return 0
    if login is None:
        raise SupportLoginMissing("ClickHouse has no users of support access: run the migration job")
    rows = (
        {
            "tenant_id": str(context.tenant_id),
            "access_id": str(access_id),
            "what": one.what,
            "key_hash": one.key_hash,
            "valid_from": f"{one.valid_from.timestamp():.3f}",
            "valid_until": f"{one.valid_until.timestamp():.3f}",
        }
        for one in hashes
    )
    body = "\n".join(json.dumps(row) for row in rows).encode()
    await clickhouse.insert(Credentials(*login), "INSERT INTO support_keys FORMAT JSONEachRow", body)
    return len(hashes)
