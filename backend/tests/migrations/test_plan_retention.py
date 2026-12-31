"""Retention of frozen plans (issue #463): 2 or 5 years by the tenant's plan, or as its contract says; then they go,
with the pins only they hold. On throwaway databases and tenants. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from local_database import connect_as
from retention_support import YEAR, Past, with_past
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from test_clickhouse_projections import Loading
from test_forecast_runs import ACTOR
from test_projection_retention import events, published, with_retention

from horizon.core.db_roles import ADMIN
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.billing import api as billing
from horizon.modules.forecasting.application.pins import pin_published_run_in
from horizon.modules.planning import api as planning
from horizon.modules.planning.application.plan_retention import ExpiredPlans, expire_plans
from horizon.modules.planning.application.versions import copy_version_in, create_version_in
from horizon.modules.planning.infrastructure import expired_plans_table, versions_table

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

PLAN_TABLES = ("plan_edits", "plan_edits_by_code", "plan_folds", "plan_folds_by_code")


@pytest.mark.parametrize(
    ("plan", "years", "kept_for"),
    [("essencial", None, 2), ("profissional", None, 5), ("enterprise", 7, 7), ("profissional", 3, 3)],
)
def test_the_period_of_each_plan_and_contract(
    migrated: str, tenants: list[TenantContext], plan: str, years: int | None, kept_for: int
) -> None:
    async def scenario(x: Past) -> None:
        run_id = await x.run(3000)
        await x.subscribe(plan, years)
        gone = await x.plan(run_id, kept_for * YEAR)
        kept = await x.plan(run_id, kept_for * 365 - 1)

        assert await x.expire_plans() == (1, 0, 0)  # the run's pin stays: another plan is on it
        assert await x.plans() == {kept}
        assert gone not in await x.plans()

    with_past(tenants, migrated, scenario)


def test_a_plan_goes_with_the_pins_only_it_holds(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        await x.subscribe("essencial")
        alone, shared = await x.run(1000), await x.run(1000)
        first = await x.plan(alone, 3 * YEAR)
        await x.plan(shared, 3 * YEAR)
        await x.plan(shared, 3 * YEAR, "superseded")
        await x.admin.execute(
            "INSERT INTO planning.adjustments (tenant_id, id, plan_version_id, seq, base_seq, operation, value, scope, "
            "first_period, last_period, reason, created_by, status, series, delta, ended_at) "
            "SELECT $1, gen_random_uuid(), $2, 1, 0, 'delta', 1, '[]', '2026-01-05', '2026-01-05', 'why', 'u', "
            "'applied', 1, 1, now() FROM (SELECT set_config('session_replication_role', 'replica', false)) s",
            x.acme.tenant_id,
            first,
        )
        await x.admin.execute(
            "INSERT INTO planning.adjustment_folds (tenant_id, plan_version_id, seq, series) VALUES ($1, $2, 1, 1)",
            x.acme.tenant_id,
            first,
        )
        await x.admin.execute(
            "INSERT INTO planning.grid_load_failures (tenant_id, plan_version_id, code) VALUES ($1, $2, 'x')",
            x.acme.tenant_id,
            first,
        )
        # A comment on the edit, its reply, and a mention in it.
        thread, reply = uuid.uuid4(), uuid.uuid4()
        for id_, root in ((thread, None), (reply, thread)):
            await x.admin.execute(
                "INSERT INTO planning.comments (tenant_id, id, plan_version_id, root_id, adjustment_id, body, "
                "created_by) SELECT $1, $2, $3, $4, CASE WHEN $4::uuid IS NULL THEN a.id END, 'x', 'u' "
                "FROM planning.adjustments a WHERE a.plan_version_id = $3",
                x.acme.tenant_id,
                id_,
                first,
                root,
            )
        await x.admin.execute(
            "INSERT INTO planning.comment_mentions (tenant_id, comment_id, place, user_id) VALUES ($1, $2, 1, 'u')",
            x.acme.tenant_id,
            reply,
        )
        assert await x.admin.fetchval("SELECT count(*) FROM planning.comments") == 2
        # A demand review, its owner and their sign-off.
        for table, more, values in (
            ("demand_reviews", "due_at, set_by", "now(), 'u'"),
            ("demand_review_owners", "user_id", "'u'"),
            ("demand_review_sign_offs", "seq, user_id", "1, 'u'"),
        ):
            await x.admin.execute(
                f"INSERT INTO planning.{table} (tenant_id, plan_version_id, round, {more}) "  # noqa: S608
                f"VALUES ($1, $2, 1, {values})",
                x.acme.tenant_id,
                first,
            )
        await x.admin.execute(
            "INSERT INTO sop.cycles (tenant_id, id, scope, month, status, stage, plan_version_id, plan_revision, "
            "created_by, ended_at) VALUES ($1, $2, 'default', '2020-01-01', 'published', 'publish', $3, 2, 'u', now())",
            x.acme.tenant_id,
            uuid.uuid4(),
            first,
        )
        await x.admin.execute("SET session_replication_role = origin")
        await x.export(alone, -1, first)
        assert await x.expire_runs() == (0, 0)  # both are pinned

        assert await x.expire_plans() == (2, 0, 1)

        for table in (
            *("adjustments", "adjustment_folds", "grid_load_failures"),
            *("comments", "comment_mentions"),
            *("demand_reviews", "demand_review_owners", "demand_review_sign_offs"),
        ):
            assert await x.admin.fetchval(f"SELECT count(*) FROM planning.{table}") == 0  # noqa: S608
        assert await x.admin.fetchval("SELECT count(*) FROM forecasting.exports") == 0
        # The S&OP cycle stays, without its plan.
        assert [tuple(row) for row in await x.admin.fetch("SELECT plan_version_id, plan_revision FROM sop.cycles")] == [
            (None, 2)
        ]
        assert await x.expire_runs() == (1, 0)
        assert await x.runs() == {shared}

    with_past(tenants, migrated, scenario)


def test_what_holds_a_frozen_plan(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        run_id = await x.run(3000)
        exported, copied, due = [await x.plan(run_id, 3 * YEAR + n) for n in (3, 2, 1)]
        await x.export(run_id, 1, exported)
        await x.export(run_id, -1, due)
        draft = await x.plan(run_id, 1, "draft", based_on=copied)
        await x.plan(run_id, 1, "superseded", based_on=due)

        async def held() -> dict[uuid.UUID, str | None]:
            return {one.plan_version_id: one.held_by for one in await planning.preview_plans(x.api, x.acme)}

        everyone = [exported, copied, due]
        assert await held() == dict.fromkeys(everyone, "no_period")  # no plan
        await x.subscribe("enterprise")
        assert await held() == dict.fromkeys(everyone, "no_period")  # a contract whose period nobody recorded
        assert await x.expire_plans() == (0, 0, 0)
        await x.subscribe("essencial", days_ago=29)
        assert await held() == dict.fromkeys(everyone, "period_changed")
        assert await x.expire_plans() == (0, 0, 0)
        await x.subscribe("profissional")
        assert await held() == {}
        await x.subscribe("essencial")
        assert await held() == {exported: "export", copied: "newer_draft", due: None}

        assert await x.expire_plans() == (1, 0, 0)
        assert await x.plans() >= {exported, copied, draft} and due not in await x.plans()
        # The version made from the deleted one stays, and names it no more. Nothing else may empty it.
        origins = await x.admin.fetch("SELECT status, based_on FROM planning.plan_versions WHERE status <> 'frozen'")
        assert {row["status"]: row["based_on"] for row in origins} == {"draft": copied, "superseded": None}
        with pytest.raises(Exception, match="never changes"):
            await x.admin.execute("UPDATE planning.plan_versions SET based_on = NULL WHERE id = $1", draft)
        await x.hold()
        assert await held() == {exported: "hold", copied: "hold"}

    with_past(tenants, migrated, scenario)


def test_plans_that_are_not_frozen_stay(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        await x.subscribe("essencial")
        run_id = await x.run(3000)
        kept = {await x.plan(run_id, 2900, status) for status in ("draft", "in_review", "published", "superseded")}
        assert await x.expire_plans() == (0, 0, 0)
        assert await x.plans() == kept and await x.expire_runs() == (0, 0)

    with_past(tenants, migrated, scenario)


def test_a_plan_number_is_never_used_again(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        await x.subscribe("essencial")
        run_id = await x.run(3000)
        await x.plan(run_id, 3 * YEAR + 1)
        await x.plan(run_id, 3 * YEAR)
        assert await x.expire_plans() == (2, 0, 1)
        async with x.api.transaction(x.acme) as connection:
            assert await versions_table.next_number(connection, "default") == 3
            assert await versions_table.next_number(connection, "other") == 1

    with_past(tenants, migrated, scenario)


def test_the_cap_and_the_clock_of_the_plans_pass(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        await x.subscribe("essencial")
        run_id = await x.run(3000)
        for n in range(3):
            await x.plan(run_id, 3 * YEAR + n)
        with pytest.raises(DBAPIError, match="clocks"):
            await x.expire_plans(clock=datetime(2020, 1, 1, tzinfo=UTC))
        with pytest.raises(DBAPIError, match="between 1 and 50"):
            await x.expire_plans(51)
        assert await x.expire_plans(1) == (1, 2, 0)
        await x.admin.execute(
            "INSERT INTO planning.expired_plans (tenant_id, plan_version_id, scope, version) "
            "SELECT $1, gen_random_uuid(), 'other', n FROM generate_series(1, 48) n",
            x.acme.tenant_id,
        )
        assert await x.expire_plans() == (1, 1, 0)
        assert await x.expire_plans() == (0, 1, 0)  # the week's 50 are used

    with_past(tenants, migrated, scenario)


def test_a_copy_made_meanwhile_keeps_the_plan(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        await x.subscribe("essencial")
        old = await x.plan(await x.run(3000), 3 * YEAR)
        other = await connect_as(ADMIN, migrated)
        try:
            async with other.transaction():
                await other.execute("SELECT 1 FROM planning.plan_versions WHERE id = $1 FOR UPDATE", old)
                passing = asyncio.create_task(x.expire_plans())
                await asyncio.sleep(0.5)
                assert not passing.done()
                await other.execute(
                    "INSERT INTO planning.plan_versions (tenant_id, id, scope, version, name, run_id, based_on, "
                    "created_by) SELECT tenant_id, gen_random_uuid(), scope, 2, 'Copy', run_id, id, 'u' "
                    "FROM planning.plan_versions WHERE id = $1",
                    old,
                )
            assert await passing == (0, 0, 0)
        finally:
            await other.close()
        assert old in await x.plans()

    with_past(tenants, migrated, scenario)


def test_a_copy_of_a_plan_that_goes_meanwhile_finds_none(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(x: Past) -> None:
        await x.subscribe("essencial")
        old = await x.plan(await x.run(3000), 3 * YEAR)

        async def copy() -> None:
            async with x.api.transaction(x.acme) as connection:
                await copy_version_in(connection, x.acme, old, None, "Copy", pin_run=pin_published_run_in, actor=ACTOR)

        async with x.work.transaction(x.acme) as connection:
            assert (await expired_plans_table.expire_plans(connection, 50, datetime.now(UTC)))[0] == 1
            copying = asyncio.create_task(copy())
            await asyncio.sleep(1)
            assert not copying.done()
        with pytest.raises(planning.PlanVersionNotFound):
            await copying

    with_past(tenants, migrated, scenario)


def test_the_30_days_are_the_databases(migrated: str, tenants: list[TenantContext]) -> None:
    """Also for a correction by SQL, and for a time that somebody writes."""

    async def scenario(x: Past) -> None:
        await x.plan(await x.run(3000), 3 * YEAR)
        for change in ("plan = 'essencial'", "frozen_plan_years = 2", "plan = 'essencial', updated_at = '2020-01-01'"):
            await x.subscribe("enterprise")
            async with x.api.transaction(x.acme) as connection:
                await connection.execute(text(f"UPDATE billing.subscriptions SET {change}"))  # noqa: S608
            assert [one.held_by for one in await planning.preview_plans(x.api, x.acme)] == ["period_changed"]
        async with x.api.transaction(x.acme) as connection:  # without a change of the period, never earlier
            await connection.execute(text("UPDATE billing.subscriptions SET updated_at = '2020-01-01'"))
        assert await x.expire_plans() == (0, 0, 0)

    with_past(tenants, migrated, scenario)


def test_the_contracts_period_is_recorded_and_not_lost_by_another_change(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Past) -> None:
        async def put(years: int | str | None) -> int | None:
            made = await billing.set_plan(
                x.api,
                x.acme,
                "enterprise",
                active_series_limit=None,
                frozen_plan_years=years,  # type: ignore[arg-type]
                actor=ACTOR,
                now=datetime.now(UTC),
            )
            return made.frozen_plan_years

        assert [await put(years) for years in (None, 8, None, "plan")] == [None, 8, 8, None]
        for years in (1, 101):
            with pytest.raises(billing.InvalidPlan):
                await put(years)
        async with x.api.transaction(x.acme) as connection:
            with pytest.raises(DBAPIError, match="subscriptions_frozen_plan_years"):
                await connection.execute(text("UPDATE billing.subscriptions SET frozen_plan_years = 1"))

    with_past(tenants, migrated, scenario)


def test_a_pass_of_the_plans_empties_clickhouse_and_is_audited(
    migrated: str, clickhouse_database: str, tenants: list[TenantContext]
) -> None:
    async def scenario(x: Loading, api: UnitOfWork) -> None:
        run_id = await x.completed_run()
        await x.project(run_id)
        await published(x, run_id)
        made = []
        for name in ("old", "new"):
            async with api.transaction(x.acme) as connection:
                made.append(
                    await create_version_in(connection, x.acme, run_id, name, pin_run=pin_published_run_in, actor=ACTOR)
                )
        old, new = (version.id for version in made)
        admin, s = await connect_as(ADMIN, migrated), x.serving
        batch = await s.identities.batch(x.acme.tenant_id)
        for table in PLAN_TABLES:
            columns = await s.clickhouse.query(
                s.admin,
                "SELECT name FROM system.columns WHERE database = currentDatabase() AND table = {t:String}",
                {"t": table},
            )
            assert {"tenant_id", "plan_version_id"} <= {str(row["name"]) for row in columns}
            for version_id in (old, new):
                await s.clickhouse.execute(
                    batch,
                    f"INSERT INTO {table} (tenant_id, plan_version_id) SELECT {{t:UUID}}, {{v:UUID}}",  # noqa: S608
                    {"t": x.acme.tenant_id, "v": version_id},
                )
        try:
            await admin.execute("SET session_replication_role = replica")
            await admin.execute(
                "UPDATE planning.plan_versions SET status = 'frozen', submitted_at = at, submitted_by = 'u', "
                "published_at = at, published_by = 'u', frozen_at = at, frozen_by = 'u' "
                "FROM (SELECT now() - interval '3 years' AS at) t WHERE id = $1",
                old,
            )
            await admin.execute(
                "INSERT INTO billing.subscriptions (tenant_id, plan, updated_at) "
                "VALUES ($1, 'essencial', now() - interval '60 days')",
                x.acme.tenant_id,
            )

            async def expire() -> ExpiredPlans:
                return await expire_plans(
                    x.work,
                    s.clickhouse,
                    await s.identities.reader(x.acme.tenant_id),
                    await s.identities.retention(s.clickhouse.database),
                    x.acme,
                    clock=datetime.now(UTC),
                    actor=ACTOR,
                )

            assert await expire() == ExpiredPlans(plans=1, waiting=0, pins=0)
            for table in PLAN_TABLES:
                left = f"SELECT count() AS n FROM {table} WHERE plan_version_id = {{v:UUID}}"  # noqa: S608
                assert [await x.rows(left, {"v": one}) for one in (old, new)] == [0, 1]
            await admin.execute("UPDATE planning.expired_plans SET expired_at = expired_at - interval '8 days'")
            assert await expire() == ExpiredPlans(0, 0, 0)
            assert await admin.fetchval("SELECT closed_at IS NOT NULL FROM planning.expired_plans")
        finally:
            await admin.close()
        assert await events(api, x, "plan_version.expired") == [
            {"plans": 1, "waiting": 0, "pins": 0},
            {"plans": 0, "waiting": 0, "pins": 0},
        ]
        assert await events(api, x, "plan_version.purged") == [
            {"plans": 1, "clickhouse_rows": 4, "closed": 0},
            {"plans": 0, "clickhouse_rows": 0, "closed": 1},
        ]

    with_retention(tenants, scenario)
