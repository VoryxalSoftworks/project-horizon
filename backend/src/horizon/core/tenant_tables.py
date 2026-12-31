"""Forced row-level security on tenant tables (08-multi-tenancy-and-security §4.2).

Every table with a `tenant_id` column gets RLS enabled and forced, so even its owner is subject to it, and the
`tenant_isolation` policy: a row is visible and writable only when its `tenant_id` equals the transaction's
`app.tenant_id` setting, which the unit of work sets with `SET LOCAL` from the `TenantContext` (#9). Without the
setting, or with the empty value it keeps after a `SET LOCAL` ends, no row matches: the query fails closed.

A module's migration calls `tenant_isolation_statements` for each tenant table it creates, then grants the DML
its runtimes need (recorded in `backend/migrations/privileges.toml`). `UNISOLATED_TENANT_TABLES` finds tenant
tables that miss any of this, and `TENANT_TABLES_WITHOUT_TENANT_INDEX` those RLS would scan in full; the
migration tests fail on either, and staging checks them nightly (§4.4).
"""

from __future__ import annotations

import re

TENANT_SETTING = "app.tenant_id"
_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_CONDITION = f"tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid"


def _condition(column: str) -> str:
    return f"{column} = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid"


# How PostgreSQL 16 prints `_CONDITION` back (pg_get_expr); the guard compares policies with it exactly.
CANONICAL_CONDITION = "(tenant_id = (NULLIF(current_setting('app.tenant_id'::text, true), ''::text))::uuid)"
_SQL_CONDITION = CANONICAL_CONDITION.replace("'", "''")  # as a SQL string literal

# The one tenant table read across tenants (ADR-0020): `core.due_work` lists what is due, for the scheduler and
# the dispatchers, so it has no RLS. It is exempt only while its columns are exactly these ids, times and counts,
# with these types: a column added or changed (a business value, say) makes the guard list it again.
CROSS_TENANT_INDEX = "core.due_work"
CROSS_TENANT_INDEX_COLUMNS = (  # sorted, with their types
    "attempts smallint",
    "due_at timestamp with time zone",
    "held_until timestamp with time zone",
    "item_id text",
    "kind text",
    "leased_until timestamp with time zone",
    "tenant_id uuid",
)
_EXEMPT = (
    f"(n.nspname || '.' || c.relname = '{CROSS_TENANT_INDEX}' AND c.relkind = 'r' AND "  # noqa: S608 - module constants only
    "(SELECT array_agg(a.attname || ' ' || format_type(a.atttypid, a.atttypmod) ORDER BY a.attname::text) "
    "FROM pg_attribute a "
    "WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped) = "
    "ARRAY[" + ", ".join(f"'{name}'" for name in CROSS_TENANT_INDEX_COLUMNS) + "])"
)

# The second tenant table read across tenants (ADR-0036): which tenants let a supplier's person in. Its rows are
# isolated as every table's, and one more policy shows the owner's functions the rows of the person that the transaction
# names. It may be there only while the table holds these two ids, and with exactly this condition.
PERSON_DIRECTORY = "suppliers.directory"
PERSON_SETTING = "app.supplier_person"
_PERSON_CONDITION = "(person_id = NULLIF(current_setting(''app.supplier_person''::text, true), ''''::text))"
_PERSON_POLICY = (
    f"(n.nspname || '.' || c.relname = '{PERSON_DIRECTORY}' AND p.polcmd = 'r' "  # noqa: S608 - module constants only
    "AND p.polroles = ARRAY[(SELECT r.oid FROM pg_roles r WHERE r.rolname = 'horizon_owner')] "
    f"AND pg_get_expr(p.polqual, p.polrelid) = '{_PERSON_CONDITION}' "
    "AND (SELECT array_agg(a.attname || ' ' || format_type(a.atttypid, a.atttypmod) ORDER BY a.attname::text) "
    "FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped) = "
    "ARRAY['person_id text', 'tenant_id uuid'])"
)

# Tenant relations without proper isolation. Proper: a table (or partition) with RLS enabled and forced, the
# `tenant_isolation` policy for every command and every role with exactly `_CONDITION`, and no other permissive
# policy that could widen it (restrictive ones only narrow). Materialized views and foreign tables with a
# `tenant_id` are always listed: they cannot be isolated this way. `CROSS_TENANT_INDEX` is exempt, and
# `PERSON_DIRECTORY` may have its one policy more.
UNISOLATED_TENANT_TABLES = f"""
SELECT n.nspname || '.' || c.relname AS name
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'm', 'f')
  AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
  AND EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped)
  AND NOT {_EXEMPT}
  AND NOT (
    c.relkind IN ('r', 'p') AND c.relrowsecurity AND c.relforcerowsecurity
    AND EXISTS (SELECT FROM pg_policy p WHERE p.polrelid = c.oid AND p.polpermissive AND p.polcmd = '*'
                AND p.polroles = '{{0}}'
                AND pg_get_expr(p.polqual, p.polrelid) = '{_SQL_CONDITION}'
                AND pg_get_expr(p.polwithcheck, p.polrelid) = '{_SQL_CONDITION}')
    AND NOT EXISTS (SELECT FROM pg_policy p WHERE p.polrelid = c.oid AND p.polpermissive AND NOT {_PERSON_POLICY}
                    AND (coalesce(pg_get_expr(p.polqual, p.polrelid), '{_SQL_CONDITION}') <> '{_SQL_CONDITION}'
                         OR coalesce(pg_get_expr(p.polwithcheck, p.polrelid), '{_SQL_CONDITION}')
                            <> '{_SQL_CONDITION}'))
  )
ORDER BY 1
"""  # noqa: S608 - module constants only


# Tenant tables without a usable index led by `tenant_id`. The policy's condition is stable within a query, so
# PostgreSQL can use such an index for it; without one, every query of every tenant reads the whole table.
# A partial or expression index does not count. A partitioned table needs a partitioned index; its partitions
# inherit it.
TENANT_TABLES_WITHOUT_TENANT_INDEX = """
SELECT n.nspname || '.' || c.relname AS name
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p')
  AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
  AND EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'tenant_id' AND NOT a.attisdropped)
  AND NOT EXISTS (
    SELECT FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
    WHERE i.indrelid = c.oid AND a.attname = 'tenant_id' AND i.indisvalid AND i.indpred IS NULL
  )
ORDER BY 1
"""


def tenant_isolation_statements(table: str, *, schema: str = "public", column: str = "tenant_id") -> list[str]:
    """The SQL that isolates one tenant table; run by the migration that creates it, as the owner.

    `column` is the tenant's id: `tenant_id` on every tenant table, `id` on the tenants table itself, whose
    rows are the tenants. The guards above check `tenant_id` tables; the tenants table has its own test.
    """
    for name in (schema, table, column):
        if not _IDENTIFIER.fullmatch(name):
            raise ValueError(f"not a plain lowercase identifier: {name!r}")
    qualified = f'"{schema}"."{table}"'
    return [
        f"ALTER TABLE {qualified} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {qualified} FORCE ROW LEVEL SECURITY",
        f"CREATE POLICY tenant_isolation ON {qualified} USING ({_condition(column)}) WITH CHECK ({_condition(column)})",
    ]
