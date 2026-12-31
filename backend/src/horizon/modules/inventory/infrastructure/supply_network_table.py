"""`inventory.supply_networks` and `inventory.supply_network_locations` (migrations 5f1c8e3a9d27 and
b83d5f0a2c71), under the tenant's RLS. Rows are only inserted: a version never changes, and the last one counts."""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    Integer,
    MetaData,
    RowMapping,
    SmallInteger,
    Table,
    Text,
    Uuid,
    insert,
    select,
    text,
)
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.modules.inventory.domain.supply_network import (
    Limit,
    NetworkVersion,
    SuppliedLocation,
    SupplyNetwork,
)

_metadata = MetaData(schema="inventory")
networks = Table(
    "supply_networks",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("created_by", Text, nullable=False),
    Column("locations", Integer, nullable=False),
)
network_locations = Table(
    "supply_network_locations",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("location_code", Text, primary_key=True),
    Column("source_location_code", Text),
    Column("supply_quantity", Float),
    Column("supply_days", SmallInteger),
    Column("supply_unit", Text),
    Column("shipping_quantity", Float),
    Column("shipping_days", SmallInteger),
    Column("shipping_unit", Text),
    Column("sells_directly", Boolean, nullable=False),
)
NEVER_SAVED = SupplyNetwork(0, None, None, ())


async def lock_network(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Let one save of the tenant's network compare and insert at a time, until this transaction ends."""
    key = f"inventory.supply_networks:{tenant_id}"
    await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


async def read_network(connection: AsyncConnection, version: int | None = None) -> SupplyNetwork | None:
    """This version, or the last one: `NEVER_SAVED` without any. None when there is no such version."""
    query = select(networks).order_by(networks.c.version.desc()).limit(1)
    if version is not None:
        query = query.where(networks.c.version == version)
    row = (await connection.execute(query)).mappings().one_or_none()
    if row is None:
        return NEVER_SAVED if version is None else None
    table = network_locations
    each = select(table).where(table.c.version == row["version"]).order_by(table.c.location_code)
    found = tuple(_location(one) for one in (await connection.execute(each)).mappings())
    return SupplyNetwork(row["version"], row["created_at"], row["created_by"], found)


async def insert_network(
    connection: AsyncConnection, tenant_id: UUID, version: int, locations: Sequence[SuppliedLocation], by: str
) -> None:
    """In one statement for all its locations: each may name one that comes after it."""
    await connection.execute(
        insert(networks).values(tenant_id=tenant_id, version=version, created_by=by, locations=len(locations))
    )
    columns = {
        "location_code": ("text", [one.location_code for one in locations]),
        "source_location_code": ("text", [one.source_location_code for one in locations]),
        "supply_quantity": ("float8", [one.supply_limit and one.supply_limit.quantity for one in locations]),
        "supply_days": ("smallint", [one.supply_limit and one.supply_limit.days for one in locations]),
        "supply_unit": ("text", [one.supply_limit and one.supply_limit.unit for one in locations]),
        "shipping_quantity": ("float8", [one.shipping_limit and one.shipping_limit.quantity for one in locations]),
        "shipping_days": ("smallint", [one.shipping_limit and one.shipping_limit.days for one in locations]),
        "shipping_unit": ("text", [one.shipping_limit and one.shipping_limit.unit for one in locations]),
        "sells_directly": ("boolean", [one.sells_directly for one in locations]),
    }
    statement = text(
        f"INSERT INTO inventory.supply_network_locations (tenant_id, version, {', '.join(columns)}) "  # noqa: S608
        "SELECT CAST(:tenant_id AS uuid), CAST(:version AS integer), u.* FROM unnest("
        + ", ".join(f"CAST(:{name} AS {kind}[])" for name, (kind, _) in columns.items())
        + ") AS u"
    )
    values = {name: given for name, (_, given) in columns.items()}
    await connection.execute(statement, {"tenant_id": tenant_id, "version": version, **values})


async def list_versions(connection: AsyncConnection, page: PageParams) -> tuple[list[NetworkVersion], str | None]:
    """The newest first."""
    rows, cursor = await paginate(
        connection,
        select(networks),
        [networks.c.version],
        page,
        query_id=query_digest("supply-network"),
        descending=True,
    )
    return [NetworkVersion(row.version, row.created_at, row.created_by, row.locations) for row in rows], cursor


def _location(row: RowMapping) -> SuppliedLocation:
    def limit(name: str) -> Limit | None:
        quantity = row[f"{name}_quantity"]
        return None if quantity is None else Limit(quantity, row[f"{name}_days"], row[f"{name}_unit"])

    return SuppliedLocation(
        row["location_code"], row["source_location_code"], limit("supply"), limit("shipping"), row["sells_directly"]
    )
