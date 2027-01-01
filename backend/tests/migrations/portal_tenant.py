"""What the supplier portal's browser test reads (apps/portal/e2e, #611): a synthetic customer with a supplier for each
person, an invitation that waits and a forecast that was sent.

    python tests/migrations/portal_tenant.py make PERSON...   # accounts of the realm `horizon-suppliers`; prints JSON
    python tests/migrations/portal_tenant.py remove TENANT    # everything of it, in every table

Written as the administrator with no trigger, in one transaction: so no worker that runs beside it is told of a copy to
prepare, which has no plan behind it. What the browser does afterwards goes through the portal's own role.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import date, timedelta
from uuid import UUID, uuid4

import asyncpg
from local_database import connect_as

from horizon.core.db_roles import ADMIN
from horizon.core.settings import load_settings

LINES = 450  # three pages
PERIODS = 12
PLANNER = "a-synthetic-planner"


@asynccontextmanager
async def _administrator() -> AsyncIterator[asyncpg.Connection]:
    settings = load_settings(local_database_role=ADMIN)
    if not settings.is_local:
        raise SystemExit("this writes synthetic tenants: it runs against a local stack only")
    connection = await connect_as(ADMIN, settings.pg_database)
    try:
        async with connection.transaction():
            await connection.execute("SET LOCAL session_replication_role = replica")
            yield connection
    finally:
        await connection.close()


async def _supplier(connection: asyncpg.Connection, tenant: UUID, person: str, number: int) -> dict[str, str]:
    supplier, share, copy = uuid4(), uuid4(), uuid4()
    names = {"supplier": f"Synthetic Packaging {number}", "forecast": f"Packaging {number}", "item": f"PACK-{number}"}
    await connection.execute(
        "INSERT INTO suppliers.suppliers (tenant_id, id, code, name, created_by) VALUES ($1, $2, $3, $4, $5)",
        tenant, supplier, f"S-{number}", names["supplier"], PLANNER,
    )  # fmt: skip
    await connection.execute(
        "INSERT INTO suppliers.people (tenant_id, id, supplier_id, email, locale, person_id, invited_by, invited_at, "
        "answer_by, mailed_at, ends_at) "
        "VALUES ($1, gen_random_uuid(), $2, $3, 'pt-BR', $4, $5, now(), now() + interval '7 days', now(), "
        "now() + interval '6 months')",
        tenant, supplier, f"{supplier.hex}@supplier.example", person, PLANNER,
    )  # fmt: skip
    await connection.execute(
        "INSERT INTO suppliers.directory (tenant_id, person_id) VALUES ($1, $2)", tenant, person
    )
    await connection.execute(
        "INSERT INTO suppliers.shares (tenant_id, id, supplier_id, name, scope, by_location, locations, periods, lines, "
        "created_by) VALUES ($1, $2, $3, $4, 'default', true, '{CD-1}', $5, $6, $7)",
        tenant, share, supplier, names["forecast"], PERIODS, LINES, PLANNER,
    )  # fmt: skip
    first = date(2027, 1, 4)
    await connection.execute(
        "INSERT INTO suppliers.copies (tenant_id, id, share_id, supplier_id, share_revision, name, by_location, "
        "plan_version_id, plan_published_at, edits_seq, status, starts, lines, missing, missing_locations, "
        "requested_by, sent_by, sent_at) "
        "VALUES ($1, $2, $3, $4, 1, $5, true, gen_random_uuid(), now(), 0, 'open', $6, $7, '{}', '{}', $8, $8, now())",
        tenant, copy, share, supplier, names["forecast"],
        [first + timedelta(weeks=week) for week in range(PERIODS + 1)], LINES, PLANNER,
    )  # fmt: skip
    await connection.execute(
        "INSERT INTO suppliers.copy_lines (tenant_id, copy_id, place, item_code, own_code, description, unit, "
        "location_code, location_name, quantities) "
        "SELECT $1, $2, n, $3 || '-' || n, 'OWN-' || n, 'Synthetic box ' || n, 'CX', 'CD-1', 'Campinas', "
        "ARRAY(SELECT (n * 10 + week)::float8 / 4 FROM generate_series(1, $4::int) AS week) "
        "FROM generate_series(1, $5::int) AS n",
        tenant, copy, names["item"], PERIODS, LINES,
    )  # fmt: skip
    return {"person": person, **names}


async def make(people: Sequence[str]) -> dict[str, object]:
    tenant = uuid4()
    customer = f"Synthetic Foods {tenant.hex[:6]}"
    async with _administrator() as connection:
        await connection.execute(
            "INSERT INTO tenancy.tenants (id, slug, name) VALUES ($1, $2, $3)", tenant, f"portal-{tenant.hex[:12]}",
            customer,
        )  # fmt: skip
        suppliers = [await _supplier(connection, tenant, person, n) for n, person in enumerate(people, start=1)]
    return {"tenant": str(tenant), "customer": customer, "lines": LINES, "suppliers": suppliers}


async def remove(tenant: UUID) -> None:
    async with _administrator() as connection:
        slug = await connection.fetchval("SELECT slug FROM tenancy.tenants WHERE id = $1", tenant)
        if slug is None or not slug.startswith("portal-"):
            raise SystemExit(f"{tenant} is no tenant of this test")
        # A partition's rows go with its table's.
        tables = await connection.fetch(
            "SELECT format('%I.%I', n.nspname, c.relname) AS name FROM pg_attribute a "
            "JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE a.attname = 'tenant_id' AND NOT a.attisdropped AND c.relkind IN ('r', 'p') AND NOT c.relispartition "
            "AND n.nspname NOT LIKE 'pg\\_%'"
        )
        for table in tables:
            await connection.execute(f"DELETE FROM {table['name']} WHERE tenant_id = $1", tenant)  # noqa: S608 - quoted above
        await connection.execute("DELETE FROM tenancy.tenants WHERE id = $1", tenant)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("make").add_argument("people", nargs="+", metavar="PERSON")
    commands.add_parser("remove").add_argument("tenant", type=UUID)
    arguments = parser.parse_args(argv)
    if arguments.command == "make":
        print(json.dumps(asyncio.run(make(arguments.people))))
    else:
        asyncio.run(remove(arguments.tenant))
    return 0


if __name__ == "__main__":
    sys.exit(main())
