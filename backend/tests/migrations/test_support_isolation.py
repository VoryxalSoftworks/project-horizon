"""Support access, attacked as the console's own database role (issue #551, ADR-0034): what the database refuses
whatever the console's code does. The views come from the catalog, so one added later is attacked as it is."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import asyncpg
import pytest
from console_support import make_tenant
from support_attacks import (
    ADA,
    BOB,
    TENANT_ADMIN,
    Attacker,
    Connect,
    approve,
    as_api,
    attacker,
    rows_of,
    run,
    shift,
)

from horizon.core.db_roles import ADMIN, API, CONSOLE, OWNER, RUNTIME_ROLES
from horizon.core.tenant_tables import TENANT_SETTING
from horizon.modules.forecasting.domain.runs import RUN_LIFETIME
from horizon.modules.forecasting.domain.schedules import SCHEDULE_KIND
from horizon.modules.ingestion.domain.source_mappings import (
    ColumnSource,
    Filter,
    Relation,
    Reread,
    Schedule,
    SourceMapping,
    Watermark,
)
from horizon.modules.tenancy.domain.support_access import FIRST_LIST, LIST_VERSION, SINCE
from horizon.modules.webhooks.domain.targets import host_of

pytestmark = pytest.mark.integration

END = "UPDATE tenancy.support_accesses SET ended_by_user = $2 WHERE id = $1"

Attack = Callable[[Attacker, UUID, list[str]], Awaitable[None]]


def attacked(migrated: str, connect: Connect, attack: Attack) -> None:
    """Runs `attack` on a tenant that has data, beside another one that has data too."""

    async def scenario() -> None:
        acme, globex = await make_tenant("acme"), await make_tenant("globex")
        views = await rows_of(connect, migrated, acme.tenant_id, globex.tenant_id)
        assert set(views) == set(SINCE)
        async with attacker(connect, migrated, acme.tenant_id) as console:
            await attack(console, globex.tenant_id, views)

    run(scenario)


def test_an_approved_access_opens_every_view(migrated: str, connect: Connect) -> None:
    """The other tests expect nothing to come out: this one shows that something would."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        assert await console.try_all(access, views) == dict.fromkeys(views, 1)  # its own row, and not globex's

    attacked(migrated, connect, attack)


def test_no_view_answers_without_an_approved_access(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        nothing = dict.fromkeys(views, 0)
        assert {view: await console.look(view, None) for view in views} == nothing  # no record at all
        assert {view: await console.look(view, uuid4()) for view in views} == nothing  # one that does not exist
        assert await console.try_all(uuid4(), views) == nothing  # a record of an access that does not exist
        access = await console.ask()
        assert await console.try_all(access, views) == nothing  # asked for, not answered

        declined = await console.ask()
        sql = "UPDATE tenancy.support_accesses SET answer = 'declined', answered_by = $2 WHERE id = $1"
        await as_api(connect, migrated, console.tenant, sql, declined, TENANT_ADMIN)
        assert await console.try_all(declined, views) == nothing

    attacked(migrated, connect, attack)


def test_an_access_that_ended_opens_nothing(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        nothing = dict.fromkeys(views, 0)

        ended = await console.ask()
        await approve(connect, migrated, console.tenant, ended)
        records = {view: await console.record(view, ended) for view in views}
        assert {view: await console.look(view, records[view]) for view in views} == dict.fromkeys(views, 1)
        await as_api(connect, migrated, console.tenant, END, ended, TENANT_ADMIN)
        # At once: also with the records that were good a moment ago.
        assert {view: await console.look(view, records[view]) for view in views} == nothing
        assert await console.try_all(ended, views) == nothing

        over = await console.ask(hours=4)
        await approve(connect, migrated, console.tenant, over)
        await shift(connect, migrated, over, timedelta(hours=3, minutes=59))
        assert await console.try_all(over, views) == dict.fromkeys(views, 1)
        await shift(connect, migrated, over, timedelta(minutes=2))  # nobody has written its end down
        assert await console.try_all(over, views) == nothing

    attacked(migrated, connect, attack)


def test_an_end_is_seen_inside_an_open_transaction(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        record = await console.record("forecast_runs", access)
        query = "SELECT count(*) FROM support.forecast_runs"
        async with console.connection.transaction():
            await console.bind(record)
            assert await console.connection.fetchval(query) == 1
            await as_api(connect, migrated, console.tenant, END, access, TENANT_ADMIN)
            assert await console.connection.fetchval(query) == 0
        # A transaction that would not see the end sees nothing from the start.
        other = await console.ask()
        await approve(connect, migrated, console.tenant, other)
        record = await console.record("forecast_runs", other)
        assert await console.look("forecast_runs", record) == 1
        assert await console.look("forecast_runs", record, isolation="repeatable_read") == 0
        assert await console.look("forecast_runs", record, isolation="serializable") == 0

    attacked(migrated, connect, attack)


def test_another_admins_or_another_tenants_access_opens_nothing(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, globex: UUID, views: list[str]) -> None:
        nothing = dict.fromkeys(views, 0)
        access = await console.ask(ADA)
        await approve(connect, migrated, console.tenant, access)
        assert await console.try_all(access, views, who=BOB) == nothing
        async with attacker(connect, migrated, globex) as elsewhere:
            assert await elsewhere.try_all(access, views) == nothing
            # Acme's record, while bound to globex: the record is acme's, and is not seen.
            record = await console.record("forecast_runs", access)
            assert await console.look("forecast_runs", record) == 1
            assert await elsewhere.look("forecast_runs", record) == 0

    attacked(migrated, connect, attack)


def test_a_tenant_changed_inside_a_statement_opens_nothing(migrated: str, connect: Connect) -> None:
    """The door is asked once a statement, and row-level security reads the bound tenant at each scan. A statement that
    binds another tenant half-way must not carry the answer over to it."""

    async def attack(console: Attacker, globex: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        for view in views:
            statement = (
                "SELECT v.tenant FROM unnest($1::uuid[]) v(tenant) "  # noqa: S608 - the views come from the catalog
                f"CROSS JOIN LATERAL (SELECT set_config('{TENANT_SETTING}', v.tenant::text, true) AS s OFFSET 0) bound "
                f"CROSS JOIN LATERAL (SELECT * FROM support.{view} WHERE bound.s IS NOT NULL OFFSET 0) shown"
            )
            seen = {}
            for name, tenants in (("own first", [console.tenant, globex]), ("other first", [globex, console.tenant])):
                record = await console.record(view, access)
                async with console.connection.transaction():
                    await console.bind(record)
                    for method in ("material", "hashjoin", "mergejoin", "memoize"):  # each tenant gets its own scan
                        await console.connection.execute(f"SET LOCAL enable_{method} = off")
                    rows = await console.connection.fetch(statement, tenants)
                seen[name] = [row["tenant"] for row in rows]
            assert globex not in seen["own first"] + seen["other first"], view
            assert seen["own first"] == [console.tenant], view  # the statement does read, so it would show the hole

    attacked(migrated, connect, attack)


def test_a_read_without_a_committed_record_answers_nothing(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        for view in views:
            query = f"SELECT count(*) FROM support.{view}"  # noqa: S608 - from the catalog
            # Record, read, and take the record back: the trick that would hide a read.
            transaction = console.connection.transaction()
            await transaction.start()
            await console.bind()
            record = await console.insert_record(view, access)
            await console.bind(record)
            assert await console.connection.fetchval(query) == 0
            async with console.connection.transaction():  # a savepoint
                assert await console.connection.fetchval(query) == 0
            await transaction.rollback()
            assert await console.look(view, record) == 0  # and it is not there afterwards

    attacked(migrated, connect, attack)


@pytest.mark.parametrize(
    "wrong",
    [
        {"action": "support_access.requested"},
        {"actor_type": "operator"},
        {"target_type": "tenant"},
        {"late": timedelta(seconds=-60)},
        {"late": timedelta(hours=1)},  # one written ahead, to go on reading after its time
    ],
    ids=str,
)
def test_only_a_fresh_record_of_a_read_counts(migrated: str, connect: Connect, wrong: dict[str, object]) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        for view in views:
            assert await console.look(view, await console.record(view, access)) == 1
            assert await console.look(view, await console.record(view, access, **wrong)) == 0

    attacked(migrated, connect, attack)


def test_a_record_opens_only_the_view_it_names(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        for named in views:
            record = await console.record(named, access)
            opened = {view: await console.look(view, record) for view in views}
            assert opened == {view: int(view == named) for view in views}

    attacked(migrated, connect, attack)


def test_a_closed_tenant_shows_nothing(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        admin = await connect(ADMIN, migrated)
        try:
            await admin.execute("UPDATE tenancy.tenants SET status = 'closing' WHERE id = $1", console.tenant)
        finally:
            await admin.close()
        assert await console.try_all(access, views) == dict.fromkeys(views, 0)

    attacked(migrated, connect, attack)


def test_the_console_role_cannot_answer_a_request(migrated: str, connect: Connect) -> None:
    """Nor give itself hours, another reader, or an access that is already approved."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        new = "INSERT INTO tenancy.support_accesses (tenant_id, id, requested_by, reason, hours, {column}) VALUES "
        new += "($1, gen_random_uuid(), 'ada', 'The forecast of December failed', 1, {value})"
        attempts: list[tuple[str, tuple[object, ...]]] = [
            ("UPDATE tenancy.support_accesses SET answer = 'approved'", ()),
            ("UPDATE tenancy.support_accesses SET answered_by = 'somebody'", ()),
            ("UPDATE tenancy.support_accesses SET answered_at = now()", ()),
            ("UPDATE tenancy.support_accesses SET ends_at = now() + interval '1 year'", ()),
            ("UPDATE tenancy.support_accesses SET hours = 4", ()),
            ("UPDATE tenancy.support_accesses SET requested_by = 'bob'", ()),
            ("UPDATE tenancy.support_accesses SET ended_at = NULL", ()),
            ("UPDATE tenancy.support_accesses SET ended_by_user = 'somebody'", ()),
            ("UPDATE tenancy.support_accesses SET lapsed = false", ()),
            ("UPDATE tenancy.support_accesses SET list_version = 2", ()),
            ("DELETE FROM tenancy.support_accesses", ()),
            ("SELECT answered_by FROM tenancy.support_accesses", ()),
            (new.format(column="answer", value="'approved'"), (console.tenant,)),
            (new.format(column="ends_at", value="now()"), (console.tenant,)),
            (new.format(column="list_version", value="2"), (console.tenant,)),
            (new.format(column="answer_by", value="now()"), (console.tenant,)),
            ("SELECT count(*) FROM forecasting.runs", ()),
            ("SELECT count(*) FROM audit.events", ()),
            (
                "INSERT INTO core.outbox (tenant_id, event_id, topic, payload) VALUES ($1, $1, 'a.b', '{}')",
                (console.tenant,),
            ),
            ("SELECT count(*) FROM core.due_work", ()),
            ("CREATE OR REPLACE FUNCTION support.reading(what text) RETURNS boolean LANGUAGE sql AS 'SELECT true'", ()),
            ("SET LOCAL ROLE horizon_owner", ()),
            ("SET LOCAL ROLE api_rt", ()),
            ("SET LOCAL session_replication_role = replica", ()),
        ]
        for sql, args in attempts:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with console.connection.transaction():
                    await console.bind()
                    await console.connection.execute(sql, *args)
        assert await console.try_all(access, views) == dict.fromkeys(views, 0)

    attacked(migrated, connect, attack)


def test_no_role_sets_a_time(migrated: str, connect: Connect) -> None:
    """The database's owner, too, gets the times of the trigger, and each step once."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute(f"SET {TENANT_SETTING} = '{console.tenant}'")
            access = uuid4()
            row = await owner.fetchrow(
                "INSERT INTO tenancy.support_accesses (tenant_id, id, requested_by, reason, hours, requested_at, "
                "answer_by, answer, answered_by, answered_at, ends_at) VALUES ($1, $2, 'ada', 'A synthetic reason', 2, "
                "'2020-01-01', '2099-01-01', 'approved', 'x', '2020-01-01', '2020-01-01') RETURNING *",
                console.tenant,
                access,
            )
            assert row["answer"] is None and row["ends_at"] is None
            assert row["answer_by"] - row["requested_at"] == timedelta(hours=72)
            answer = (
                "UPDATE tenancy.support_accesses SET answer = 'approved', answered_by = 'x', "
                "ends_at = '2099-01-01' WHERE id = $1 RETURNING ends_at - answered_at"
            )
            assert await owner.fetchval(answer, access) == timedelta(hours=2)
            for change in (
                "answer = 'declined'",  # answered once
                "hours = 4",
                "reason = 'Another synthetic reason'",
                "reads = 5",
                "lapsed = true",  # its time is not over
                "reads = 1, ended_by_user = 'x'",  # two steps at once
                "ends_at = '2099-01-01'",  # no step at all
            ):
                with pytest.raises(asyncpg.CheckViolationError):
                    await owner.execute(f"UPDATE tenancy.support_accesses SET {change}")  # noqa: S608 - the above
            await owner.execute("UPDATE tenancy.support_accesses SET ended_by_user = 'x'")
            for change in ("ended_by_user = NULL", "ended_by_platform = 'x'", "reads = 1", "lapsed = true"):
                with pytest.raises(asyncpg.CheckViolationError, match="has ended"):
                    await owner.execute(f"UPDATE tenancy.support_accesses SET {change}")  # noqa: S608 - the above
        finally:
            await owner.close()

    attacked(migrated, connect, attack)


@pytest.mark.parametrize("hours", [0, 5])
def test_an_access_never_lasts_more_than_four_hours(migrated: str, connect: Connect, hours: int) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        with pytest.raises(asyncpg.CheckViolationError):
            await console.ask(hours=hours)

    attacked(migrated, connect, attack)


def test_an_answer_that_comes_late_is_refused(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await shift(connect, migrated, access, timedelta(hours=72, minutes=1))
        with pytest.raises(asyncpg.CheckViolationError, match="does not wait"):
            await approve(connect, migrated, console.tenant, access)

    attacked(migrated, connect, attack)


def test_the_views_show_only_the_listed_columns(migrated: str, connect: Connect) -> None:
    """Reviewed by hand: no id of a user, no key or place of a file, no hash, no secret."""

    async def scenario() -> dict[str, list[str]]:
        connection = await connect(CONSOLE, migrated)
        try:
            rows = await connection.fetch(
                "SELECT c.relname, a.attname FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid "
                "WHERE c.relnamespace = 'support'::regnamespace AND a.attnum > 0 ORDER BY c.relname, a.attnum"
            )
            shown: dict[str, list[str]] = {}
            for row in rows:
                shown.setdefault(row["relname"], []).append(row["attname"])
            return shown
        finally:
            await connection.close()

    assert asyncio.run(scenario()) == {
        "data_loads": [
            *("id", "filename", "file_format", "size", "status", "rejection", "created_at"),
            *("batch_id", "dataset", "batch_status", "rows", "problems", "window_first", "window_last"),
            *("batch_created_at", "batch_finished_at"),
        ],
        "data_quality": ["batch_id", "grain", "rows", "findings", "totals", "created_at"],
        "forecast_runs": [
            *("id", "scope", "status", "error_code", "as_of", "horizon", "snapshot_id", "inventory_snapshot_id"),
            *("configuration", "code_version", "created_at", "finished_at", "published_at"),
        ],
        "plan_versions": [
            *("id", "scope", "version", "name", "status", "revision", "run_id", "based_on", "created_at"),
            *("submitted_at", "review_due_at", "published_at", "freezes_at", "superseded_at", "frozen_at"),
        ],
        "forecast_schedules": [
            *("scope", "every", "weekday", "at_time", "time_zone", "paused", "created_at", "updated_at"),
            *("next_start_at", "failed_starts"),
        ],
        "settings": [
            *("referential_integrity", "quality_changed_at", "a_share", "b_share", "x_limit", "y_limit"),
            *("service_levels", "segmentation_changed_at", "lead_time_days", "lead_time_deviation_days"),
            *("review_days", "inventory_changed_at"),
        ],
        "agents": [
            *("id", "name", "status", "version", "created_at", "enrolment_expires_at", "certificate_expires_at"),
            *("last_seen_at", "revoked_at"),
        ],
        "source_mappings": [
            *("id", "agent_id", "name", "dataset", "feeds", "status", "latest_version", "approved_version"),
            *("created_at", "run_version", "run_code", "run_database_code", "ran_at", "read_through"),
        ],
        "source_mapping_versions": ["mapping_id", "version", "created_at", "approved_at", "definition"],
        "run_numbers": ["id", "snapshot_id", "horizon", "keys", "bucket", "loaded_at", "pruned_at"],
        "plan_numbers": [
            *("id", "run_id", "revision", "first_period", "periods", "bucket", "demand_types", "by_code", "loaded_at"),
            *("failure_code", "failed_at", "applied_seq", "last_seq", "folded_seq", "failed_seqs"),
        ],
        "webhooks": ["id", "host", "events", "created_at", "failing_since", "disabled_at"],
        "webhook_deliveries": [
            *("id", "webhook_id", "event_id", "event_type", "event_at", "status", "attempts", "next_attempt_at"),
            *("response_status", "error_code", "created_at", "finished_at"),
        ],
    }


def test_the_views_read_only_these_tables(migrated: str, connect: Connect) -> None:
    """What the product adds beside them stays closed until a new version of the list names it: S&OP cycles, the supply
    network, automatic purchases."""

    async def scenario() -> set[str]:
        owner = await connect(OWNER, migrated)
        try:
            rows = await owner.fetch(
                "SELECT DISTINCT d.refobjid::regclass::text AS name FROM pg_rewrite r "
                "JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = r.oid "
                "AND d.refclassid = 'pg_class'::regclass AND d.refobjid <> r.ev_class "
                "WHERE r.ev_class IN (SELECT oid FROM pg_class WHERE relnamespace = 'support'::regnamespace)"
            )
            return {row["name"] for row in rows}
        finally:
            await owner.close()

    assert asyncio.run(scenario()) == {
        *("forecasting.runs", "forecasting.run_schedules", "core.due_work", "tenancy.tenants"),
        *("ingestion.uploads", "ingestion.batches", "ingestion.dq_reports", "ingestion.dq_settings"),
        *("ingestion.agents", "ingestion.source_mappings", "ingestion.source_mapping_versions"),
        *("ingestion.source_mapping_runs", "planning.plan_versions", "planning.demand_reviews"),
        *("ingestion.demand_snapshots", "forecasting.run_projections", "forecasting.pruned_projections"),
        *("planning.grid_loads", "planning.grid_load_failures", "planning.adjustments", "planning.adjustment_folds"),
        *("inventory.segmentation_settings", "inventory.policies", "webhooks.endpoints", "webhooks.deliveries"),
    }


def test_every_view_asks_and_only_the_console_reads_them(migrated: str, connect: Connect) -> None:
    async def scenario() -> tuple[list[asyncpg.Record], set[str]]:
        owner = await connect(OWNER, migrated)
        try:
            views = await owner.fetch(
                "SELECT c.relname AS name, c.relkind AS kind, r.rolname AS owner, "
                "coalesce(c.reloptions, '{}') AS options, pg_get_viewdef(c.oid) AS query "
                "FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
                "WHERE c.relnamespace = 'support'::regnamespace"
            )
            readers = await owner.fetch(
                "SELECT r.rolname FROM pg_roles r CROSS JOIN pg_class c WHERE r.rolname = ANY($1::text[]) "
                "AND c.relnamespace = 'support'::regnamespace AND has_table_privilege(r.oid, c.oid, 'SELECT')",
                list(RUNTIME_ROLES),
            )
            return views, {row["rolname"] for row in readers}
        finally:
            await owner.close()

    views, readers = asyncio.run(scenario())

    assert readers == {CONSOLE}
    for view in views:
        assert (view["kind"], view["owner"]) == (b"v", OWNER), view["name"]
        assert "security_barrier=true" in view["options"], view["name"]
        assert "security_invoker=true" not in view["options"], view["name"]
        # Its rows are those of the tenant that the door names, not only of the one bound when they are read.
        asked = rf"\btenant_id = \( SELECT support\.reading\('{view['name']}'::text\) AS reading\)"
        assert re.search(asked, view["query"]), view["query"]


def test_a_run_that_was_lost_is_shown_as_failed(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        seen = []
        for age in (RUN_LIFETIME - timedelta(minutes=5), RUN_LIFETIME + timedelta(minutes=5)):
            admin = await connect(ADMIN, migrated)
            try:
                sql = "UPDATE forecasting.runs SET created_at = now() - $2::interval WHERE tenant_id = $1"
                await admin.execute(sql, console.tenant, age)
            finally:
                await admin.close()
            record = await console.record("forecast_runs", access)
            async with console.connection.transaction():
                await console.bind(record)
                seen.append(
                    tuple(await console.connection.fetchrow("SELECT status, error_code FROM support.forecast_runs"))
                )
        assert seen == [("running", None), ("failed", "run_lost")]

    attacked(migrated, connect, attack)


def test_no_statement_of_the_api_role_makes_a_request(migrated: str, connect: Connect) -> None:
    """The two sides are never one: whoever answers cannot ask."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        for sql in (
            "INSERT INTO tenancy.support_accesses (tenant_id, id, requested_by, reason, hours) "
            "VALUES ($1, gen_random_uuid(), 'ada', 'The forecast of December failed', 1)",
            "SELECT count(*) FROM support.forecast_runs WHERE $1::uuid IS NOT NULL",
        ):
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await as_api(connect, migrated, console.tenant, sql, console.tenant)

    assert API != CONSOLE
    attacked(migrated, connect, attack)


@pytest.mark.parametrize(
    ("view", "order", "index"),
    [
        ("forecast_runs", "created_at DESC, id DESC", "runs_by_creation"),
        ("data_loads", "id DESC", "uploads_pkey"),
        ("plan_versions", "created_at DESC, id DESC", "ix_plan_versions_newest"),
        ("forecast_schedules", "scope", "run_schedules_pkey"),
        ("agents", "id DESC", "agents_pkey"),
        ("source_mappings", "id DESC", "source_mappings_pkey"),
        ("source_mapping_versions", "mapping_id DESC, version DESC", "source_mapping_versions_pkey"),
        ("webhooks", "id DESC", "endpoints_pkey"),
        ("webhook_deliveries", "id DESC", "deliveries_pkey"),
    ],
)
def test_a_page_reads_its_own_rows_only(migrated: str, connect: Connect, view: str, order: str, index: str) -> None:
    """A barrier view is planned by itself: it has to say its order, or each page sorts every row of the tenant."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        async with console.connection.transaction():
            await console.bind()
            for method in ("seqscan", "bitmapscan"):  # the tables are nearly empty here
                await console.connection.execute(f"SET LOCAL enable_{method} = off")
            sql = f"EXPLAIN SELECT * FROM support.{view} ORDER BY {order} LIMIT 51"  # noqa: S608 - the cases above
            plan = "\n".join(row[0] for row in await console.connection.fetch(sql))
        assert index in plan
        assert "Sort" not in plan and "Hash" not in plan, plan

    attacked(migrated, connect, attack)


def test_settings_are_read_by_their_newest_row(migrated: str, connect: Connect) -> None:
    """`inventory.policies` has rows for each item-location: the defaults are found by index, whatever their number."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        async with console.connection.transaction():
            await console.bind()
            await console.connection.execute("SET LOCAL enable_seqscan = off")
            await console.connection.execute("SET LOCAL enable_bitmapscan = off")
            rows = await console.connection.fetch("EXPLAIN SELECT * FROM support.settings")
        plan = "\n".join(row[0] for row in rows)
        assert "policies_newest" in plan and "segmentation_settings_newest" in plan
        assert "Sort" not in plan, plan

    attacked(migrated, connect, attack)


# ---- the list that an access was approved for (issue #595) ------------------------------------------------- #


def test_an_access_shows_only_the_list_it_was_approved_for(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        for version in range(FIRST_LIST, LIST_VERSION + 1):
            access = await console.ask()
            await approve(connect, migrated, console.tenant, access, version)
            assert await console.try_all(access, views) == {view: int(SINCE[view] <= version) for view in views}

    attacked(migrated, connect, attack)


def test_an_access_from_before_the_change_has_the_first_list(migrated: str, connect: Connect) -> None:
    """An approval that names no list, as those of the API before the change: the column's default, which rows that
    were there got too."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        sql = "UPDATE tenancy.support_accesses SET answer = 'approved', answered_by = $2 WHERE id = $1"
        await as_api(connect, migrated, console.tenant, sql, access, TENANT_ADMIN)
        assert await console.try_all(access, views) == {view: int(SINCE[view] == FIRST_LIST) for view in views}

    attacked(migrated, connect, attack)


def test_only_the_approval_sets_the_list(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        change = "UPDATE tenancy.support_accesses SET {step} WHERE id = $1"
        refused = (asyncpg.CheckViolationError,)

        async def api(step: str) -> None:
            await as_api(connect, migrated, console.tenant, change.format(step=step), access)

        for step in (
            "list_version = 2",  # before an answer
            "list_version = 2, answer = 'declined', answered_by = 'x'",
            f"list_version = {LIST_VERSION + 1}, answer = 'approved', answered_by = 'x'",  # one that is not there yet
            "list_version = 0, answer = 'approved', answered_by = 'x'",
        ):
            with pytest.raises(refused):
                await api(step)
        await api("list_version = 1, answer = 'approved', answered_by = 'x'")
        for step in ("list_version = 2", "list_version = 2, ended_by_user = 'x'"):  # nobody widens an open one
            with pytest.raises(refused):
                await api(step)
        assert await console.try_all(access, views) == {view: int(SINCE[view] == FIRST_LIST) for view in views}

        owner = await connect(OWNER, migrated)
        try:
            await owner.execute(f"SET {TENANT_SETTING} = '{console.tenant}'")
            asked = (
                "INSERT INTO tenancy.support_accesses (tenant_id, id, requested_by, reason, hours, list_version) "
                "VALUES ($1, gen_random_uuid(), 'ada', 'A synthetic reason', 1, 2) RETURNING list_version"
            )
            assert await owner.fetchval(asked, console.tenant) == FIRST_LIST
        finally:
            await owner.close()

    attacked(migrated, connect, attack)


def test_a_view_that_is_not_on_the_list_is_empty(migrated: str, connect: Connect) -> None:
    """A view that a migration adds and forgets to put on the list."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute(
                "CREATE VIEW support.forgotten WITH (security_barrier) AS SELECT a.id FROM ingestion.agents a "
                "WHERE a.tenant_id = (SELECT support.reading('forgotten'))"
            )
            await owner.execute(f"GRANT SELECT ON support.forgotten TO {CONSOLE}")
        finally:
            await owner.close()
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        assert await console.try_all(access, ["agents", "forgotten"]) == {"agents": 1, "forgotten": 0}

    attacked(migrated, connect, attack)


# ---- what the views show ------------------------------------------------------------------------------------ #

MARK = "SYNTHETIC-MARK"  # stands in everything that must not be shown
ADDRESS = "ana.synthetic@example.com"
URL = f"https://Hooks.Example.com/{MARK}/in?token={MARK}"
MAPPING = SourceMapping(
    source="erp",
    dataset="demand_history",
    relation=Relation("dbo", "SD2010"),
    columns={
        "item_code": ColumnSource("column", "D2_COD"),
        "quantity": ColumnSource("sum", "D2_QUANT"),
        "demand_type": ColumnSource("constant", MARK),
        "snapshot_date": ColumnSource("today"),
    },
    schedule=Schedule(daily_at="05:00"),
    filters=(Filter("D2_CLIENTE", "in", (MARK, f"{MARK}-2")), Filter("D2_VEND", "ne", (MARK,))),
    watermark=Watermark("D2_EMISSAO", "time", 24),
    reread=Reread(35, 7),
    text_dates=True,
    time_zone="America/Sao_Paulo",
)


async def _seen(console: Attacker, view: str, access: UUID) -> list[asyncpg.Record]:
    record = await console.record(view, access)
    async with console.connection.transaction():
        await console.bind(record)
        return list(await console.connection.fetch(f"SELECT * FROM support.{view}"))  # noqa: S608 - the tests name it


async def _as_admin(connect: Connect, database: str, *statements: tuple[str, tuple[object, ...]]) -> None:
    connection = await connect(ADMIN, database)
    try:
        await connection.execute("SET session_replication_role = replica")
        for sql, args in statements:
            await connection.execute(sql, *args)
    finally:
        await connection.close()


def test_nothing_that_was_left_out_is_shown(migrated: str, connect: Connect) -> None:
    """Marks in whatever a view must not show: users, secrets, hashes, the rest of an address, values of filters and
    constants, a field of a mapping that a later version of the product adds. Then every view is read as text."""

    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        document = MAPPING.as_dict()
        document["password"] = MARK
        document["relation"]["note"] = MARK
        document["schedule"]["note"] = MARK
        document["columns"]["item_code"]["note"] = MARK
        document["filters"][0]["note"] = MARK
        document["columns"]["later"] = {"kind": "expression", "value": MARK}  # a kind that nobody has judged yet
        tenant = (console.tenant,)
        name = f"Plano <{ADDRESS}>, {ADDRESS}@{MARK} e B2B"
        await _as_admin(
            connect,
            migrated,
            (
                "UPDATE planning.plan_versions SET name = $2, status = 'frozen', created_by = $3, submitted_by = $3, "
                "submitted_at = now(), published_by = $3, published_at = now(), frozen_by = $3, frozen_at = now() "
                "WHERE tenant_id = $1",
                (*tenant, name, MARK),
            ),
            (
                "INSERT INTO planning.demand_reviews (tenant_id, plan_version_id, due_at, round, set_by) "
                "SELECT tenant_id, id, now(), 1, $2 FROM planning.plan_versions WHERE tenant_id = $1",
                (*tenant, MARK),
            ),
            ("UPDATE forecasting.run_schedules SET saved_by = $2 WHERE tenant_id = $1", (*tenant, MARK)),
            ("UPDATE forecasting.runs SET requested_by = $2 WHERE tenant_id = $1", (*tenant, MARK)),
            (
                "UPDATE ingestion.agents SET name = $2, certificate_sha256 = repeat('d', 64), "
                "next_certificate_sha256 = repeat('e', 64), next_certificate_expires_at = now() WHERE tenant_id = $1",
                (*tenant, name),
            ),
            ("UPDATE ingestion.source_mappings SET name = $2 WHERE tenant_id = $1", (*tenant, name)),
            (
                "UPDATE ingestion.source_mapping_versions SET mapping = $2::text::jsonb, sha256 = repeat('f', 64) "
                "WHERE tenant_id = $1",
                (*tenant, json.dumps(document)),
            ),
            (
                "UPDATE webhooks.endpoints SET url = $2, secret = $3::text::bytea, secret_key = $3::text::bytea, "
                "previous_secret = $3::text::bytea, previous_secret_key = $3::text::bytea, created_by = $3 "
                "WHERE tenant_id = $1",
                (*tenant, URL, MARK),
            ),
            (
                "UPDATE webhooks.deliveries SET data = jsonb_build_object('note', $2::text) WHERE tenant_id = $1",
                (*tenant, MARK),
            ),
        )
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        shown = {view: await _seen(console, view, access) for view in views}

        assert all(len(rows) == 1 for rows in shown.values())
        for view, rows in shown.items():
            text = " ".join(str(value) for row in rows for value in row.values())
            for hidden in (MARK, MARK.encode().hex(), ADDRESS, "user-ana", "d" * 64, "e" * 64, "f" * 64):
                assert hidden not in text, view
        for view in ("plan_versions", "agents", "source_mappings"):
            assert shown[view][0]["name"] == "Plano …@… …@… e B2B"
        assert json.loads(shown["source_mapping_versions"][0]["definition"]) == {
            "source": "erp",
            "dataset": "demand_history",
            "relation": {"schema": "dbo", "name": "SD2010"},
            "columns": {
                "item_code": {"kind": "column", "value": "D2_COD"},
                "quantity": {"kind": "sum", "value": "D2_QUANT"},
                "demand_type": {"kind": "constant"},
                "snapshot_date": {"kind": "today"},
                "later": {"kind": "expression"},
            },
            "filters": [
                {"column": "D2_CLIENTE", "op": "in", "values": 2},
                {"column": "D2_VEND", "op": "ne", "values": 1},
            ],
            "grain": None,
            "watermark": {"column": "D2_EMISSAO", "kind": "time", "overlap": 24},
            "history_from": None,
            "reread": {"periods": 35, "full_every_days": 7},
            "schedule": {"every_minutes": None, "daily_at": "05:00"},
            "text_dates": True,
            "time_zone": "America/Sao_Paulo",
        }

    attacked(migrated, connect, attack)


def test_the_host_is_the_one_the_audit_log_shows(migrated: str, connect: Connect) -> None:
    async def attack(console: Attacker, _: UUID, views: list[str]) -> None:
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)
        for url in (URL, "https://a.example.com", "https://a.example.com:443/x", "https://a.example.com?token=x:1/@"):
            sql = "UPDATE webhooks.endpoints SET url = $2 WHERE tenant_id = $1"
            await _as_admin(connect, migrated, (sql, (console.tenant, url)))
            [row] = await _seen(console, "webhooks", access)
            assert row["host"] == host_of(url)

    attacked(migrated, connect, attack)


def test_what_is_looked_up_beside_a_row_is_of_its_tenant(migrated: str, connect: Connect) -> None:
    """The deadline, the next start, the last run and the settings come from a second table. Globex has rows there with
    the same ids and acme has none, then acme has its own."""

    async def attack(console: Attacker, globex: UUID, views: list[str]) -> None:
        day = datetime(2027, 1, 4, 9, tzinfo=UTC)

        def beside(tenant: UUID, number: int) -> list[tuple[str, tuple[object, ...]]]:
            """Rows of `tenant` beside acme's plan, schedule and mapping."""
            own, at = (tenant, console.tenant), day + timedelta(days=number)
            return [
                (
                    "INSERT INTO planning.demand_reviews (tenant_id, plan_version_id, due_at, round, set_by) "
                    "SELECT $1, id, $3, 1, 'x' FROM planning.plan_versions WHERE tenant_id = $2",
                    (*own, at),
                ),
                (
                    "INSERT INTO core.due_work (tenant_id, kind, item_id, due_at, attempts) "
                    "VALUES ($1, $2, 'default', $3, $4)",
                    (tenant, SCHEDULE_KIND, at, number),
                ),
                (
                    "INSERT INTO ingestion.source_mapping_runs (tenant_id, mapping_id, version, code, ran_at) "
                    "SELECT $1, id, $4, 'ok', $3 FROM ingestion.source_mappings WHERE tenant_id = $2",
                    (*own, at, number),
                ),
                (
                    "INSERT INTO inventory.policies "
                    "(tenant_id, id, save_id, item_code, location_code, lead_time_days, recorded_at) "
                    "VALUES ($1, gen_random_uuid(), gen_random_uuid(), '', '', $2, $3)",
                    (tenant, float(number), at),
                ),
                (
                    "INSERT INTO inventory.segmentation_settings "
                    "(tenant_id, id, a_share, b_share, x_limit, y_limit, service_levels, recorded_at) "
                    "VALUES ($1, gen_random_uuid(), 0.5, 0.9, $2, 9, '{}', $3)",
                    (tenant, float(number), at),
                ),
            ]

        columns = {
            "plan_versions": ("review_due_at",),
            "forecast_schedules": ("next_start_at", "failed_starts"),
            "source_mappings": ("ran_at", "run_version"),
            "settings": ("lead_time_days", "inventory_changed_at", "x_limit", "segmentation_changed_at"),
        }
        access = await console.ask()
        await approve(connect, migrated, console.tenant, access)

        async def seen() -> dict[str, tuple[object, ...]]:
            found = {}
            for view, names in columns.items():
                [row] = await _seen(console, view, access)
                found[view] = tuple(row[name] for name in names)
            return found

        await _as_admin(
            connect,
            migrated,
            *beside(globex, 7),
            ("UPDATE ingestion.dq_settings SET referential_integrity = 'warning' WHERE tenant_id = $1", (globex,)),
        )
        assert await seen() == {view: (None,) * len(names) for view, names in columns.items()}
        [saved] = await _seen(console, "settings", access)
        assert saved["referential_integrity"] == "blocking"

        # A policy of one item is no default, however new it is; and the newest of the defaults counts.
        item = (
            "INSERT INTO inventory.policies "
            "(tenant_id, id, save_id, item_code, location_code, lead_time_days, recorded_at) "
            "VALUES ($1, gen_random_uuid(), gen_random_uuid(), $2, '', 99, $3)"
        )
        await _as_admin(
            connect,
            migrated,
            *beside(console.tenant, 2),
            (item, (console.tenant, "SKU-1", day + timedelta(days=30))),
            (item, (console.tenant, "", day)),
        )
        at = day + timedelta(days=2)
        assert await seen() == {
            "plan_versions": (at,),
            "forecast_schedules": (at, 2),
            "source_mappings": (at, 2),
            "settings": (2.0, at, 2.0, at),
        }

    attacked(migrated, connect, attack)
