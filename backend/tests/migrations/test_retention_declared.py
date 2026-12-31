"""The declaration of how long each store keeps its data (issue #464, `horizon.core.retention`) against the databases'
catalogs, the lake's layout, the bucket policies and the document. Run `make up` first."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import uuid
from collections.abc import Awaitable, Callable
from datetime import date
from pathlib import Path

import asyncpg
import pytest

from horizon.core import retention
from horizon.core.clickhouse import ClickHouse, admin_credentials
from horizon.core.db_roles import ADMIN, OWNER, RUNTIME_ROLES, WORKER
from horizon.core.lake import DataClass, LakeLayout, LakePrefix
from horizon.core.retention import BUCKETS, CLICKHOUSE, POSTGRESQL, EnforcedBy, Retention, documented
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints import scheduler, worker
from horizon.modules.audit.domain.schedule import DIGEST_LIFE
from horizon.modules.forecasting.application import run_retention
from horizon.modules.planning.application import plan_retention

ROOT = Path(__file__).resolve().parents[3]
Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]
TABLES = """
SELECT n.nspname || '.' || c.relname AS name,
       EXISTS (SELECT FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'tenant_id'
               AND NOT a.attisdropped) AS of_a_tenant
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'p', 'm', 'f') AND NOT c.relispartition
  AND n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
"""
DEFINERS = """
SELECT n.nspname || '.' || p.proname AS name, p.prosrc AS body, p.prorettype = 'trigger'::regtype AS of_a_trigger,
       ARRAY(SELECT r FROM unnest($1::text[]) r WHERE has_function_privilege(r, p.oid, 'EXECUTE')) AS roles
FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE p.prosecdef
"""
CASCADES = """
SELECT conrelid::regclass::text AS child, confrelid::regclass::text AS parent
FROM pg_constraint WHERE contype = 'f' AND confdeltype = 'c'
"""


def undeclared(actual: set[str], declared: set[str]) -> tuple[set[str], set[str]]:
    """What the store has and nobody declared, and what is declared and gone."""
    return actual - declared, declared - actual


def by(declared: dict[str, Retention], enforced: EnforcedBy) -> dict[str, str]:
    return {name: each.name for name, each in declared.items() if each.by is enforced}


def deletes(body: str, table: str) -> bool:
    return re.search(rf"DELETE FROM {re.escape(table)}\b", body) is not None  # noqa: S608


def scheduled_kinds() -> set[str]:
    """The kinds the scheduler starts, each the name of a workflow some worker runs."""
    kinds = set(scheduler.starters(None, None, None))  # type: ignore[arg-type] - only the names are read
    run = {
        workflow.__temporal_workflow_definition.name  # type: ignore[attr-defined]
        for registration in (*worker.REGISTRY.values(), *(make() for make in worker.LAZY_REGISTRY.values()))
        for workflow in registration.workflows
    }
    return kinds & run


async def _fetch(
    connect: Connect, database: str, *queries: tuple[str, tuple[object, ...]]
) -> list[list[asyncpg.Record]]:
    owner = await connect(OWNER, database)
    try:
        return [list(await owner.fetch(query, *args)) for query, args in queries]
    finally:
        await owner.close()


@pytest.mark.integration
@pytest.mark.whole
def test_every_table_is_declared(migrated: str, connect: Connect) -> None:
    async def scenario() -> tuple[list[asyncpg.Record], list[asyncpg.Record]]:
        [before] = await _fetch(connect, migrated, (TABLES, ()))
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute("CREATE TABLE forecasting.forgotten (tenant_id uuid NOT NULL)")
        finally:
            await owner.close()
        [after] = await _fetch(connect, migrated, (TABLES, ()))
        return before, after

    before, after = asyncio.run(scenario())
    assert undeclared({row["name"] for row in before}, set(POSTGRESQL)) == (set(), set()), (
        "declare how long it is kept, and what deletes it, in horizon.core.retention"
    )
    assert undeclared({row["name"] for row in after}, set(POSTGRESQL)) == ({"forecasting.forgotten"}, set())
    tenants = {row["name"] for row in before if row["of_a_tenant"]}
    assert not tenants & set(by(dict(POSTGRESQL), EnforcedBy.NOBODY)), "a tenant's table is never kept for good"


async def _clickhouse_tables(database: str) -> dict[str, tuple[str, bool]]:
    """Each table's engine, whole, and whether the retention role may delete from it."""
    settings = load_settings(local_database_role=ADMIN)
    clickhouse, admin = ClickHouse.from_settings(settings), admin_credentials(settings)
    assert clickhouse is not None and admin is not None
    try:
        rows = await clickhouse.query(
            admin,
            "SELECT t.name AS name, t.engine_full AS engine, t.name IN (SELECT table FROM system.grants "
            "WHERE database = {db:String} AND role_name = {role:String} AND access_type = 'ALTER DELETE') AS deletes "
            "FROM system.tables t WHERE t.database = {db:String} AND t.engine != 'View'",  # which holds no rows
            {"db": database, "role": f"{database}_retention"},
        )
        return {str(row["name"]): (str(row["engine"]), bool(int(str(row["deletes"])))) for row in rows}
    finally:
        await clickhouse.aclose()


@pytest.mark.integration
@pytest.mark.whole
def test_every_clickhouse_table_is_declared_and_what_deletes_it_may(clickhouse_database: str) -> None:
    tables = asyncio.run(_clickhouse_tables(clickhouse_database))
    assert undeclared(set(tables), set(CLICKHOUSE)) == (set(), set()), "declare it in horizon.core.retention"
    declared = dict(CLICKHOUSE)
    passes = by(declared, EnforcedBy.WORKFLOW)
    assert set(passes) == {name for name, (_, may_delete) in tables.items() if may_delete}
    assert set(by(declared, EnforcedBy.VIEW)) == {
        name for name, (engine, _) in tables.items() if engine.startswith("Merge(")
    }
    expiring = {name for name, (engine, _) in tables.items() if " TTL " in engine}
    assert expiring == set(by(declared, EnforcedBy.TTL))
    assert all(f"TTL toDateTime({column})" in tables[name][0] for name, column in by(declared, EnforcedBy.TTL).items())
    assert set(by(declared, EnforcedBy.NOBODY)) == {"schema_migrations"}
    assert set(passes.values()) <= scheduled_kinds()
    assert {name for name, kind in passes.items() if kind == "run-retention"} <= set(run_retention.TABLES)
    assert {name for name, kind in passes.items() if kind == "plan-retention"} == set(plan_retention.TABLES)


@pytest.mark.integration
@pytest.mark.whole
def test_what_is_declared_enforces_it(migrated: str, connect: Connect) -> None:
    held = "SELECT t AS name FROM unnest($1::text[]) t WHERE has_table_privilege($2, t, 'DELETE')"
    declared = dict(POSTGRESQL)
    passes = by(declared, EnforcedBy.WORKFLOW)
    definers, cascades, deletable = asyncio.run(
        _fetch(connect, migrated, (DEFINERS, (list(RUNTIME_ROLES),)), (CASCADES, ()), (held, (list(passes), WORKER)))
    )
    functions = {row["name"]: row for row in definers}
    for table, name in by(declared, EnforcedBy.FUNCTION).items():
        function = functions[name]
        dropped = table == "audit.events" and "DROP TABLE audit.%I" in function["body"]
        assert dropped or deletes(function["body"], table), f"{name} does not delete {table}"
        assert len(function["roles"]) == 1, f"{name} is for one role"
    for table, parent in by(declared, EnforcedBy.CASCADE).items():
        assert (table, parent) in {(row["child"], row["parent"]) for row in cascades}
    for table, name in by(declared, EnforcedBy.TRIGGER).items():
        assert deletes(functions[name]["body"], table) and not functions[name]["roles"]
    assert set(passes.values()) <= scheduled_kinds()
    assert {row["name"] for row in deletable} == set(passes)
    for table in by(declared, EnforcedBy.ERASURE):
        found = [row["name"] for row in definers if not row["of_a_trigger"] and deletes(row["body"], table)]
        assert not found, f"something deletes {table}"


def _prefixes_of_the_layout() -> set[str]:
    """Every prefix `LakeLayout` can make, with the tenant left out."""
    layout = LakeLayout(TenantContext(uuid.uuid4()))
    values = {"UUID": uuid.uuid4(), "date": date(2026, 1, 1), "str": "demand_history"}
    made = set()
    for name, method in inspect.getmembers(layout, inspect.ismethod):
        signature = inspect.signature(method)
        if name.startswith("_") or signature.return_annotation != LakePrefix.__name__:
            continue
        prefix = method(*(values[str(each.annotation)] for each in signature.parameters.values()))
        made.add(prefix.key.replace(layout.root, "tenant=*/"))
    return made


@pytest.mark.whole
def test_every_lake_prefix_is_declared() -> None:
    made = _prefixes_of_the_layout()
    assert {key.split("/")[1] for key in made} == {each.value for each in DataClass}, "the scan finds every method"
    granted = set()
    for policy in (ROOT / "infra/lake/policies").glob("*.json"):
        for statement in json.loads(policy.read_text(encoding="utf-8"))["Statement"]:
            for resource in statement["Resource"]:
                _, _, key = resource.partition("${bucket}/")
                if key:
                    granted.add(key.replace("*/*", "*/").removesuffix("*"))
    assert len(granted) > 6
    for key in made:
        assert [name for name in BUCKETS if key.startswith(name)], f"declare {key} in horizon.core.retention"
    for key in granted:  # a grant may be wider than one prefix
        assert [name for name in BUCKETS if key.startswith(name) or name.startswith(key)], f"declare {key}"
    for name in BUCKETS:
        assert [key for key in granted if key.startswith(name) or name.startswith(key)], f"{name} is gone"


def test_the_lifecycle_rules_are_the_ones_declared() -> None:
    rules = json.loads((ROOT / "infra/lake/retention.json").read_text(encoding="utf-8"))
    declared = by(dict(BUCKETS), EnforcedBy.LIFECYCLE)
    assert set(declared.values()) == {*rules["classes"], "audit_digests"}
    days = {"30 days": 30, "7 days": 7, "3 years": 3 * 365, "6 years": 6 * 365 + 2}
    for prefix, rule in declared.items():
        spec = rules["classes"].get(rule) or rules[rule]
        assert spec["delete_after_days"] == days[BUCKETS[prefix].kept], prefix
    assert rules["audit_digests"]["delete_after_days"] == DIGEST_LIFE.days
    assert BUCKETS["tenant=*/outputs/forecast_runs/"].name in scheduled_kinds()


def test_the_document_lists_the_declaration() -> None:
    text = (ROOT / "docs/01-architecture/02-data-platform.md").read_text(encoding="utf-8")
    listed = text.split("<!-- retention -->")[1].split("<!-- /retention -->")[0]
    rows = [tuple(cell.strip() for cell in line.strip("|").split("|")) for line in listed.strip().splitlines()[2:]]
    assert rows == documented()


def test_what_is_kept_until_erasure_names_nothing_that_enforces_it() -> None:
    for each in (*POSTGRESQL.values(), *CLICKHOUSE.values(), *BUCKETS.values()):
        named = each.by not in (EnforcedBy.ERASURE, EnforcedBy.NOBODY)
        assert bool(each.name) == named and each.kept
    assert "#462" in retention.EnforcedBy.ERASURE.value


def test_the_document_lists_what_an_erasure_keeps() -> None:
    text = (ROOT / "docs/01-architecture/08-multi-tenancy-and-security.md").read_text(encoding="utf-8")
    listed = text.split("<!-- kept-after-erasure -->")[1].split("<!-- /kept-after-erasure -->")[0]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in listed.strip().splitlines()[2:]]
    assert rows == [
        [f"`{table}`", each.why, each.how_long, each.basis] for table, each in retention.KEPT_AFTER_ERASURE.items()
    ]


def test_the_backups_age_out_as_a_certificate_says() -> None:
    text = (ROOT / "docs/01-architecture/12-observability-and-reliability.md").read_text(encoding="utf-8")
    assert f"PITR {retention.BACKUP_DAYS} days" in text
    assert f"No copy of any store lives longer than {retention.BACKUP_DAYS} days" in text
