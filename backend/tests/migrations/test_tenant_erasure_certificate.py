"""When a certificate of erasure may be issued, and what goes when the kept records' time is over (issue #462,
ADR-0028), by direct SQL on a migrated throwaway database. Run `make up` first."""

from __future__ import annotations

from uuid import uuid4

import asyncpg
import pytest
from erasure_support import Bound, Connect, address_rule, closed, later, rows_of
from test_cross_tenant_storage import ACME, GLOBEX
from test_tenant_erasure import on, refusal, status, two_tenants

from horizon.core.db_roles import API, OWNER

pytestmark = pytest.mark.integration
CERTIFY = f"SELECT tenancy.certify_erasure('{'ab' * 32}', now())"


async def erased(admin: asyncpg.Connection, offboard: Bound, days_ago: int = 8) -> None:
    """Acme erased, with nothing found since `days_ago`; a day of usage and one event of a user are kept."""
    await two_tenants(admin)
    await admin.execute(
        "INSERT INTO billing.usage_daily (tenant_id, meter, day, quantity) "
        "SELECT $1, meter, current_date - 20, 5 "
        "FROM unnest(ARRAY['active_series', 'planner_seats', 'storage_bytes']) meter",
        ACME,
    )
    await admin.execute(
        "INSERT INTO audit.events (tenant_id, id, actor_type, actor_id, action, target_type, target_id, details, ip) "
        "VALUES ($1, gen_random_uuid(), 'user', $2, 'user.deactivated', 'user', $3, '{}', '192.0.2.1')",
        ACME,
        str(uuid4()),
        str(uuid4()),
    )
    await offboard.begin(await closed(admin, ACME, "acme"))
    await offboard.erase()
    await offboard.fetch("SELECT tenancy.end_erasure_look(now())")
    await later(admin, ACME, days_ago)


async def with_the_rule(connect: Connect, database: str, period: str = "6 months") -> None:
    owner = await connect(OWNER, database)
    try:
        await address_rule(owner, period)
    finally:
        await owner.close()


def test_no_certificate_without_the_rule_for_addresses(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await erased(admin, offboard)
        await admin.execute("DROP FUNCTION IF EXISTS audit.address_retention()")  # as before #498
        for call in ("SELECT tenancy.certificate_facts(now())", CERTIFY):
            assert "no rule clears the addresses and browsers" in await refusal(offboard.fetch(call))
        await with_the_rule(connect, migrated, "7 months")
        assert "longer than 6 months" in await refusal(offboard.fetch(CERTIFY))
        assert await status(admin) == "erasing"
        await with_the_rule(connect, migrated)
        await offboard.fetch(CERTIFY)
        assert await status(admin) == "erased"

    on(connect, migrated, scenario)


def test_a_certificate_needs_seven_days_with_nothing_found(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await erased(admin, offboard, days_ago=6)
        await with_the_rule(connect, migrated)
        assert "needs 7 days" in await refusal(offboard.fetch(CERTIFY))
        await later(admin, ACME, 2)
        await admin.execute("INSERT INTO billing.subscriptions (tenant_id, plan) VALUES ($1, 'essencial')", ACME)
        assert "still has rows" in await refusal(offboard.fetch(CERTIFY))
        await offboard.erase()  # found now: the 7 days start again
        assert "not over" in await refusal(offboard.fetch(CERTIFY))
        await offboard.fetch("SELECT tenancy.end_erasure_look(now())")
        assert "needs 7 days" in await refusal(offboard.fetch(CERTIFY))
        await later(admin, ACME, 8)
        await offboard.fetch(CERTIFY)

        row = await admin.fetchrow("SELECT * FROM tenancy.tenants WHERE id = $1", ACME)
        assert (row["status"], row["name"], row["slug"]) == ("erased", "erased", f"erased-{ACME.hex}")
        await admin.execute("INSERT INTO tenancy.tenants (id, slug, name) VALUES ($1, 'acme', 'Acme')", uuid4())
        assert "not begun, or is over" in await refusal(offboard.fetch(CERTIFY))

    on(connect, migrated, scenario)


def test_what_is_kept_goes_when_its_time_is_over_and_the_tenant_last(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await erased(admin, offboard)
        await with_the_rule(connect, migrated)
        api = Bound(await connect(API, migrated), ACME)

        async def over(who: Bound) -> bool:
            return bool((await who.fetch("SELECT tenancy.expire_erased(now()) AS over"))[0]["over"])

        async def usage() -> int:
            return int(await admin.fetchval("SELECT count(*) FROM billing.usage_daily"))

        try:
            assert not await over(api)  # not certified
            await offboard.fetch(CERTIFY)
            assert await admin.fetchval("SELECT kind FROM core.due_work WHERE tenant_id = $1", ACME) == "erased-records"
            assert not await over(api) and not await over(Bound(api.connection, GLOBEX))
            assert await usage() == 3  # one of each meter

            await admin.execute("SET session_replication_role = replica")  # six years later
            await admin.execute("UPDATE billing.usage_daily SET day = day - 2200")
            await later(admin, ACME, 2200)
            await admin.execute("SET session_replication_role = origin")
            await admin.execute(
                "INSERT INTO tenancy.retention_holds (tenant_id, reference) VALUES ($1, 'CASE-1')", ACME
            )
            assert not await over(api) and await usage() == 3
            await admin.execute("DELETE FROM tenancy.retention_holds")
            assert not await over(api) and await usage() == 0  # its events are still there
            await admin.execute("SET session_replication_role = replica")  # their month is dropped, for all tenants
            await admin.execute("DELETE FROM audit.events WHERE tenant_id = $1", ACME)
            await admin.execute("SET session_replication_role = origin")
            assert await over(api)
        finally:
            await api.connection.close()
        assert not any((await rows_of(admin, ACME)).values())
        assert await status(admin, GLOBEX) == "active"

    on(connect, migrated, scenario)


def test_the_users_a_tenant_s_log_names_are_its_own(migrated: str, connect: Connect) -> None:
    async def scenario(admin: asyncpg.Connection, offboard: Bound) -> None:
        await erased(admin, offboard)
        assert len(await offboard.fetch("SELECT tenancy.known_users()")) == 2
        assert await Bound(offboard.connection, GLOBEX).fetch("SELECT tenancy.known_users()") == []

    on(connect, migrated, scenario)
