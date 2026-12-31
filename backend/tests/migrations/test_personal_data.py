"""The declaration of where a user's personal data is (issue #465, ADR-0027) against the migrated database's catalog and
against the document that lists what a deletion keeps. Run `make up` first."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

import asyncpg
import pytest

from horizon.core.clickhouse import ClickHouse, admin_credentials
from horizon.core.db_roles import ADMIN, OWNER
from horizon.core.personal_data import CLICKHOUSE_COLUMNS, OTHER_COLUMNS, USER_DATA, OnDeletion
from horizon.core.settings import load_settings
from horizon.modules.tenancy.api import kept_after_deletion

SECURITY = Path(__file__).resolve().parents[3] / "docs/01-architecture/08-multi-tenancy-and-security.md"
Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
# Every column but those of types that cannot hold a text: a type this list does not know is checked too.
COLUMNS = """
SELECT n.nspname || '.' || c.relname AS name, a.attname AS column
FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'm', 'f') AND NOT c.relispartition AND a.attnum > 0 AND NOT a.attisdropped
  AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
  AND a.atttypid::regtype::text NOT IN ('uuid', 'uuid[]', 'boolean', 'smallint', 'integer', 'bigint', 'numeric', 'real',
      'double precision', 'date', 'time without time zone', 'timestamp with time zone', 'date[]', 'integer[]',
      'bigint[]', 'double precision[]')
"""


@pytest.mark.integration
@pytest.mark.whole
def test_every_column_that_can_hold_text_is_declared(migrated: str, connect: Connect) -> None:
    async def read() -> set[tuple[str, str]]:
        owner = await connect(OWNER, migrated)
        try:
            return {(row["name"], row["column"]) for row in await owner.fetch(COLUMNS)}
        finally:
            await owner.close()

    users = {(each.table, column) for each in USER_DATA for column in each.holds}
    others = {(table, column) for table, columns in OTHER_COLUMNS.items() for column in columns}
    actual = asyncio.run(read())
    assert len(actual) > 100, "the scan finds the columns"
    assert actual - users - others == set(), "declare them in horizon.core.personal_data: a user's data, or not?"
    assert (users | others) - actual == set(), "these are gone: remove them from horizon.core.personal_data"
    deliveries = {("notifications.deliveries", "status"), ("notifications.deliveries", "error_code")}
    assert users & others == set() and deliveries <= users


@pytest.mark.integration
@pytest.mark.whole
def test_every_clickhouse_column_that_can_hold_text_is_declared(clickhouse_database: str) -> None:
    settings = load_settings(local_database_role=ADMIN)

    async def read() -> set[tuple[str, str]]:
        clickhouse, admin = ClickHouse.from_settings(settings), admin_credentials(settings)
        assert clickhouse is not None and admin is not None
        try:
            rows = await clickhouse.query(
                admin,
                "SELECT table, name FROM system.columns WHERE database = {db:String} "
                "AND table NOT IN (SELECT name FROM system.tables WHERE database = {db:String} AND engine = 'View') "
                "AND match(type, 'String|JSON|Object|Dynamic|Variant|IPv[46]|Enum')",
                {"db": clickhouse_database},
            )
            return {(str(row["table"]), str(row["name"])) for row in rows}
        finally:
            await clickhouse.aclose()

    declared = {(table, column) for table, columns in CLICKHOUSE_COLUMNS.items() for column in columns}
    assert asyncio.run(read()) == declared, "a user's data in ClickHouse needs an export and a deletion there"


def test_what_is_kept_has_a_reason_and_a_time() -> None:
    for place in USER_DATA:
        kept = place.on_deletion is OnDeletion.KEEP
        assert (bool(place.reason), bool(place.kept_for)) == (kept, kept), place.table
        assert (place.clears is not None) == (place.on_deletion is OnDeletion.CLEAR), place.table


def test_the_security_document_lists_what_a_deletion_keeps() -> None:
    text = SECURITY.read_text(encoding="utf-8")
    listed = text.split("<!-- kept-after-deletion -->")[1].split("<!-- /kept-after-deletion -->")[0]
    rows = [tuple(cell.strip() for cell in line.strip("|").split("|")) for line in listed.strip().splitlines()[2:]]
    assert rows == kept_after_deletion()
