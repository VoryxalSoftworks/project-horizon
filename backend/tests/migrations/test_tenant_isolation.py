"""Roles, grants and forced row-level security after `alembic upgrade head`, on a throwaway database of the
local stack (08-multi-tenancy-and-security §4.2–4.4). Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

import asyncpg
import declared_privileges
import pytest

from horizon.core.db_roles import API, OWNER, RUNTIME_GRANTS, RUNTIME_ROLES, WORKER
from horizon.core.tenant_tables import (
    CANONICAL_CONDITION,
    CROSS_TENANT_INDEX,
    TENANT_SETTING,
    TENANT_TABLES_WITHOUT_TENANT_INDEX,
    UNISOLATED_TENANT_TABLES,
    tenant_isolation_statements,
)

pytestmark = pytest.mark.integration

BACKEND = Path(__file__).resolve().parents[2]
Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]  # the `connect` fixture


async def _rows(connect: Connect, role: str, database: str, query: str, *args: object) -> list[asyncpg.Record]:
    connection = await connect(role, database)
    try:
        return list(await connection.fetch(query, *args))
    finally:
        await connection.close()


@pytest.mark.whole
def test_every_tenant_table_has_forced_rls(migrated: str, connect: Connect) -> None:
    assert asyncio.run(_rows(connect, OWNER, migrated, UNISOLATED_TENANT_TABLES)) == []


@pytest.mark.whole
def test_every_tenant_table_has_an_index_led_by_tenant_id(migrated: str, connect: Connect) -> None:
    assert asyncio.run(_rows(connect, OWNER, migrated, TENANT_TABLES_WITHOUT_TENANT_INDEX)) == []


def test_postgres_prints_the_policy_as_the_guard_expects(migrated: str, connect: Connect) -> None:
    async def printed() -> str:
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute("CREATE TABLE probe (tenant_id uuid NOT NULL)")
            for statement in tenant_isolation_statements("probe"):
                await owner.execute(statement)
            return str(
                await owner.fetchval(
                    "SELECT pg_get_expr(polqual, polrelid) FROM pg_policy WHERE polrelid = 'probe'::regclass"
                )
            )
        finally:
            await owner.close()

    assert asyncio.run(printed()) == CANONICAL_CONDITION, (
        "this PostgreSQL version prints the policy differently: update CANONICAL_CONDITION in tenant_tables.py"
    )


async def _grants(connect: Connect, database: str) -> dict[str, dict[str, set[str]]]:
    connection = await connect(OWNER, database)
    try:
        rows = await connection.fetch(RUNTIME_GRANTS, list(RUNTIME_ROLES))
    finally:
        await connection.close()
    grants: dict[str, dict[str, set[str]]] = {role: {} for role in RUNTIME_ROLES}
    for row in rows:
        grants[row["role"]].setdefault(row["object"], set()).add(row["privilege"])
    return grants


@pytest.mark.whole
def test_runtime_grants_match_the_declared_matrix(migrated: str, connect: Connect) -> None:
    declared = declared_privileges.declared()

    actual = asyncio.run(_grants(connect, migrated))

    assert set(declared) == set(RUNTIME_ROLES), "the declared grants list every runtime role"
    assert actual == {role: {t: set(p) for t, p in declared[role].items()} for role in RUNTIME_ROLES}


def test_a_grant_is_declared_once() -> None:
    first = ("privileges.toml", {API: {"planning.comments": ["SELECT"]}})
    later = ("new.toml", {API: {"planning.other": ["SELECT"]}, WORKER: {"planning.comments": ["SELECT"]}})
    assert declared_privileges.joined([first, later])[API] == {
        "planning.comments": ["SELECT"],
        "planning.other": ["SELECT"],
    }
    with pytest.raises(ValueError, match=r"new\.toml declares again for api_rt: planning\.comments"):
        declared_privileges.joined([first, ("new.toml", first[1])])


def test_the_grant_check_sees_public_column_and_sequence_grants(migrated: str, connect: Connect) -> None:
    async def scenario() -> dict[str, dict[str, set[str]]]:
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute("CREATE TABLE shared (id int, tenant_id uuid)")
            await owner.execute("GRANT SELECT ON shared TO PUBLIC")  # reaches every runtime role
            await owner.execute(f'GRANT UPDATE (id) ON shared TO "{WORKER}"')
            await owner.execute("CREATE SEQUENCE counter")
            await owner.execute(f'GRANT USAGE ON SEQUENCE counter TO "{API}"')
        finally:
            await owner.close()
        return await _grants(connect, migrated)

    grants = asyncio.run(scenario())

    added = {
        role: {name: privileges for name, privileges in held.items() if name.startswith("public.")}
        for role, held in grants.items()
    }
    assert added[API] == {"public.shared": {"SELECT"}, "public.counter": {"USAGE"}}
    assert added[WORKER] == {"public.shared": {"SELECT"}, "public.shared(id)": {"UPDATE"}}


def test_runtime_roles_own_nothing_and_cannot_create(migrated: str, connect: Connect) -> None:
    owned = asyncio.run(
        _rows(
            connect,
            OWNER,
            migrated,
            """SELECT c.relname FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner
               WHERE r.rolname = ANY($1::text[])
               UNION ALL SELECT n.nspname FROM pg_namespace n JOIN pg_roles r ON r.oid = n.nspowner
               WHERE r.rolname = ANY($1::text[])""",
            list(RUNTIME_ROLES),
        )
    )
    assert owned == []
    can_create = asyncio.run(
        _rows(
            connect,
            OWNER,
            migrated,
            """SELECT r.rolname, n.nspname FROM pg_roles r CROSS JOIN pg_namespace n
               WHERE r.rolname = ANY($1::text[]) AND n.nspname NOT LIKE 'pg\\_%' AND n.nspname <> 'information_schema'
               AND has_schema_privilege(r.rolname, n.oid, 'CREATE')""",
            list(RUNTIME_ROLES),
        )
    )
    assert can_create == []


# -- A tenant table made with the helper, as a module's migration will make it -------------------------------

TENANT_A, TENANT_B = str(uuid.uuid4()), str(uuid.uuid4())


async def _make_tenant_table(connect: Connect, database: str) -> None:
    owner = await connect(OWNER, database)
    try:
        await owner.execute("CREATE TABLE demo (id serial PRIMARY KEY, tenant_id uuid NOT NULL, label text)")
        for statement in tenant_isolation_statements("demo"):
            await owner.execute(statement)
        await owner.execute(f'GRANT SELECT, INSERT ON demo TO "{API}"')
        await owner.execute(f'GRANT USAGE ON SEQUENCE demo_id_seq TO "{API}"')
    finally:
        await owner.close()
    api = await connect(API, database)
    try:
        for tenant in (TENANT_A, TENANT_B):
            async with api.transaction():
                await api.execute(f"SET LOCAL {TENANT_SETTING} = '{tenant}'")
                await api.execute("INSERT INTO demo (tenant_id, label) VALUES ($1, 'row')", uuid.UUID(tenant))
    finally:
        await api.close()


def test_a_runtime_sees_only_its_tenant_and_nothing_without_one(migrated: str, connect: Connect) -> None:
    async def scenario() -> tuple[int, list[str], int]:
        await _make_tenant_table(connect, migrated)
        api = await connect(API, migrated)
        try:
            without = await api.fetchval("SELECT count(*) FROM demo")
            async with api.transaction():
                await api.execute(f"SET LOCAL {TENANT_SETTING} = '{TENANT_A}'")
                seen = [str(r["tenant_id"]) for r in await api.fetch("SELECT tenant_id FROM demo")]
            after = await api.fetchval("SELECT count(*) FROM demo")  # the setting is '' once the transaction ends
            return without, seen, after
        finally:
            await api.close()

    without, seen, after = asyncio.run(scenario())

    assert (without, seen, after) == (0, [TENANT_A], 0)


def test_a_runtime_cannot_write_another_tenants_row(migrated: str, connect: Connect) -> None:
    async def scenario() -> None:
        await _make_tenant_table(connect, migrated)
        api = await connect(API, migrated)
        try:
            async with api.transaction():
                await api.execute(f"SET LOCAL {TENANT_SETTING} = '{TENANT_A}'")
                await api.execute("INSERT INTO demo (tenant_id, label) VALUES ($1, 'x')", uuid.UUID(TENANT_B))
        finally:
            await api.close()

    with pytest.raises(asyncpg.InsufficientPrivilegeError, match="row-level security"):
        asyncio.run(scenario())


def test_the_owner_is_subject_to_rls_too(migrated: str, connect: Connect) -> None:
    asyncio.run(_make_tenant_table(connect, migrated))

    assert asyncio.run(_rows(connect, OWNER, migrated, "SELECT * FROM demo")) == []


@pytest.mark.parametrize(
    "statement",
    [
        "ALTER TABLE demo DISABLE ROW LEVEL SECURITY",
        "ALTER TABLE demo NO FORCE ROW LEVEL SECURITY",
        "DROP POLICY tenant_isolation ON demo",
        f'SET ROLE "{OWNER}"',
        "CREATE TABLE sneaky (tenant_id uuid)",
        "SET row_security = off; SELECT * FROM demo",
    ],
)
def test_a_runtime_cannot_get_around_rls(migrated: str, connect: Connect, statement: str) -> None:
    async def scenario() -> None:
        await _make_tenant_table(connect, migrated)
        for role in (API, WORKER):
            connection = await connect(role, migrated)
            try:
                with pytest.raises(asyncpg.PostgresError):
                    await connection.execute(statement)
            finally:
                await connection.close()

    asyncio.run(scenario())


def test_the_guard_catches_a_tenant_table_without_proper_isolation(migrated: str, connect: Connect) -> None:
    async def scenario() -> list[str]:
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute("CREATE TABLE careless (tenant_id uuid NOT NULL)")
            await owner.execute("CREATE TABLE half (tenant_id uuid NOT NULL)")
            await owner.execute("ALTER TABLE half ENABLE ROW LEVEL SECURITY")  # enabled, not forced, no policy
            await owner.execute("CREATE TABLE open (tenant_id uuid NOT NULL)")  # forced, but the policy lets all in
            await owner.execute("ALTER TABLE open ENABLE ROW LEVEL SECURITY")
            await owner.execute("ALTER TABLE open FORCE ROW LEVEL SECURITY")
            await owner.execute("CREATE POLICY anything ON open USING (true)")
            await owner.execute("CREATE TABLE widened (tenant_id uuid NOT NULL)")  # right policy plus a permissive one
            for statement in tenant_isolation_statements("widened"):
                await owner.execute(statement)
            await owner.execute("CREATE POLICY also ON widened FOR SELECT USING (true)")
            await owner.execute("CREATE TABLE sound (tenant_id uuid NOT NULL)")  # the helper's isolation: not flagged
            for statement in tenant_isolation_statements("sound"):
                await owner.execute(statement)
            await owner.execute("CREATE MATERIALIZED VIEW snapshot AS SELECT tenant_id FROM sound")  # no RLS possible
            return sorted(r["name"] for r in await owner.fetch(UNISOLATED_TENANT_TABLES))
        finally:
            await owner.close()

    assert asyncio.run(scenario()) == [
        "public.careless",
        "public.half",
        "public.open",
        "public.snapshot",
        "public.widened",
    ]


def test_the_cross_tenant_index_is_exempt_only_while_it_holds_ids_and_times(migrated: str, connect: Connect) -> None:
    async def scenario() -> tuple[list[str], list[str]]:
        owner = await connect(OWNER, migrated)
        try:
            before = sorted(r["name"] for r in await owner.fetch(UNISOLATED_TENANT_TABLES))
            await owner.execute("ALTER TABLE core.due_work ADD COLUMN note text")  # a value slipped into the index
            after = sorted(r["name"] for r in await owner.fetch(UNISOLATED_TENANT_TABLES))
            await owner.execute("ALTER TABLE core.due_work DROP COLUMN note")
            return before, after
        finally:
            await owner.close()

    before, after = asyncio.run(scenario())
    assert CROSS_TENANT_INDEX not in before
    assert CROSS_TENANT_INDEX in after


def test_the_index_guard_catches_tables_rls_would_scan_in_full(migrated: str, connect: Connect) -> None:
    """RLS filters every query by `tenant_id`; without an index led by it, each query reads the whole table."""

    async def scenario() -> list[str]:
        owner = await connect(OWNER, migrated)
        try:
            for statement in (
                "CREATE TABLE unindexed (tenant_id uuid NOT NULL, id uuid NOT NULL)",
                "CREATE TABLE id_first (tenant_id uuid NOT NULL, id uuid PRIMARY KEY)",
                "CREATE INDEX ON id_first (id, tenant_id)",  # tenant_id not first: no help
                "CREATE TABLE partial (tenant_id uuid NOT NULL, id uuid NOT NULL)",
                "CREATE INDEX ON partial (tenant_id) WHERE id IS NOT NULL",  # partial: not every query
                "CREATE TABLE keyed (tenant_id uuid NOT NULL, id uuid NOT NULL, PRIMARY KEY (tenant_id, id))",
                "CREATE TABLE by_date (tenant_id uuid NOT NULL, day date NOT NULL) PARTITION BY RANGE (day)",
                "CREATE INDEX ON by_date (tenant_id, day)",  # partitions inherit it
                "CREATE TABLE by_date_2026 PARTITION OF by_date FOR VALUES FROM ('2026-01-01') TO ('2027-01-01')",
            ):
                await owner.execute(statement)
            return sorted(r["name"] for r in await owner.fetch(TENANT_TABLES_WITHOUT_TENANT_INDEX))
        finally:
            await owner.close()

    assert asyncio.run(scenario()) == ["public.id_first", "public.partial", "public.unindexed"]
