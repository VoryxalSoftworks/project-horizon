"""`tenancy.erasures` and the functions that erase a tenant's rows (migration 20261226_1800_tenant_erasure). The rules
are in the functions: `offboard_rt` can only call them."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.tenancy.domain.erasure import Erasure, Held
from horizon.modules.tenancy.domain.errors import ErasureRefused

BATCH = 10_000  # rows of one table a transaction; the function takes no more
_REFUSED = "TE001"


@asynccontextmanager
async def refusals() -> AsyncIterator[None]:
    """A refusal of the database as an `ErasureRefused`, in its words."""
    try:
        yield
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) != _REFUSED:
            raise
        said = getattr(error.orig.__cause__, "message", None) if error.orig is not None else None
        raise ErasureRefused(str(said or "the database refused the erasure")) from None


async def select_erasure(connection: AsyncConnection, tenant_id: UUID) -> Erasure | None:
    query = text(
        "SELECT closing_id, begun_at, held, found_at, erased_at, certified_at, certificate_sha256 "
        "FROM tenancy.erasures WHERE tenant_id = :tenant"
    ).columns(held=JSONB)
    row = (await connection.execute(query, {"tenant": tenant_id})).one_or_none()
    return None if row is None else Erasure(*row)


async def count_rows(connection: AsyncConnection) -> tuple[dict[str, int], dict[str, int]]:
    """The bound tenant's rows by table: those an erasure takes, and those it keeps."""
    rows = await connection.execute(text("SELECT table_name, kept, row_count FROM tenancy.count_tenant_rows()"))
    erased: dict[str, int] = {}
    kept: dict[str, int] = {}
    for name, is_kept, count in rows:
        found = kept if is_kept else erased
        found[name] = found.get(name, 0) + count
    return erased, kept


async def begin(
    connection: AsyncConnection,
    closing_id: UUID,
    *,
    slug: str,
    reference: str,
    held: Mapping[str, Held],
    clock: datetime,
) -> None:
    async with refusals():
        await connection.execute(
            text("SELECT tenancy.begin_erasure(:closing, :slug, :reference, CAST(:held AS jsonb), :clock)").bindparams(
                bindparam("closing", closing_id)
            ),
            {"slug": slug, "reference": reference, "held": json.dumps(held), "clock": clock},
        )


async def go_on(connection: AsyncConnection, *, found: bool, clock: datetime) -> None:
    """Refused while the tenant is on hold. `found`: another store still has something, which is about to go."""
    async with refusals():
        await connection.execute(
            text("SELECT tenancy.continue_erasure(:found, :clock)"), {"found": found, "clock": clock}
        )


async def erase_batch(connection: AsyncConnection, *, clock: datetime) -> int:
    """Delete some rows of one table, and return how many; 0 when no table has any."""
    async with refusals():
        query = text("SELECT erased FROM tenancy.erase_rows(:size, :clock)")
        return (await connection.execute(query, {"size": BATCH, "clock": clock})).scalar_one_or_none() or 0


async def end_look(connection: AsyncConnection, *, clock: datetime) -> None:
    """Record that no store has anything. Refused when a table still has a row."""
    async with refusals():
        await connection.execute(text("SELECT tenancy.end_erasure_look(:clock)"), {"clock": clock})


async def known_users(connection: AsyncConnection) -> list[UUID]:
    """The users that the bound tenant's audit log and list of members name."""
    return list((await connection.execute(text("SELECT tenancy.known_users()"))).scalars())


async def certificate_facts(connection: AsyncConnection, *, clock: datetime) -> dict[str, object]:
    """What PostgreSQL still has of the tenant and until when. Refused while a certificate may not be issued."""
    async with refusals():
        query = text("SELECT tenancy.certificate_facts(:clock) AS facts").columns(facts=JSONB)
        return dict((await connection.execute(query, {"clock": clock})).scalar_one())


async def certify(connection: AsyncConnection, sha256: str, *, clock: datetime) -> datetime:
    """Keep the certificate's hash. The tenant is erased from here on, and its row has no name."""
    async with refusals():
        query = text("SELECT tenancy.certify_erasure(:sha256, :clock)")
        certified: datetime = (await connection.execute(query, {"sha256": sha256, "clock": clock})).scalar_one()
        return certified


async def look_at_erased(connection: AsyncConnection, *, clock: datetime) -> datetime | None:
    """Clear and delete what the tenant kept and is past its period. When to look again; None once nothing is left."""
    async with refusals():
        query = text("SELECT tenancy.look_at_erased(:clock)")
        again: datetime | None = (await connection.execute(query, {"clock": clock})).scalar_one()
        return again
