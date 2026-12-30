"""The supplier portal, attacked as its own database role (issue #145, ADR-0036): what the database refuses whatever the
portal's code does. The views come from the catalog, so one added later is attacked as it is."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import timedelta
from uuid import UUID, uuid4

import asyncpg
import pytest
from console_support import make_tenant
from supplier_attacks import (
    NEW_COPY,
    NEW_LINE,
    NEW_SHARE,
    READY,
    SEND,
    VIEWS,
    Attacker,
    Connect,
    Supplier,
    Work,
    attacker,
)

from horizon.core.db_roles import ADMIN, API, IDENTITY, OWNER, RUNTIME_ROLES, SUPPLIER, WORKER
from horizon.core.tenant_tables import PERSON_DIRECTORY, PERSON_SETTING, TENANT_SETTING, UNISOLATED_TENANT_TABLES

pytestmark = pytest.mark.integration

FIRST_VIEWS = {"copies", "copy_lines"}
END_PERSON = "UPDATE suppliers.people SET ended_by = 'an-admin', ended_at = now() WHERE id = $1"
END_SUPPLIER = "UPDATE suppliers.suppliers SET ended_by = 'an-admin', ended_at = now() WHERE id = $1"
WITHDRAW = "UPDATE suppliers.copies SET status = 'withdrawn', closed_by = 'a-planner' WHERE id = $1"
CUSTOMERS = "SELECT tenant_id, accepted FROM supplier_portal.customers()"


class Scene:
    """Acme shares with two suppliers, and globex with one. Ana reads for acme's first, and Bia for its second. Ana's
    account has access to globex too, for another supplier."""

    def __init__(self, work: Work, portal: Attacker, views: list[str], ana: Supplier, bia: Supplier, far: Supplier):
        self.work, self.portal, self.views = work, portal, views
        self.ana, self.bia, self.far = ana, bia, far
        self.one, self.nothing = dict.fromkeys(views, 1), dict.fromkeys(views, 0)

    async def sees(self, who: Supplier, **changes: str) -> dict[str, int]:
        return await self.portal.look(who.tenant, who.person, self.views, **changes)


Attack = Callable[[Scene], Awaitable[None]]


def attacked(database: str, connect: Connect, attack: Attack) -> None:
    async def scenario() -> None:
        acme, globex = (await make_tenant("acme")).tenant_id, (await make_tenant("globex")).tenant_id
        work = Work(connect, database)
        ana = await work.reading(acme, "ana", "ITEM-OF-ANA")
        bia = await work.reading(acme, "bia", "ITEM-OF-BIA")
        far = await work.reading(globex, "ana", "ITEM-OF-GLOBEX")
        async with attacker(connect, database) as portal:
            views = [row["relname"] for row in await portal.connection.fetch(VIEWS)]
            assert set(views) >= FIRST_VIEWS
            await attack(Scene(work, portal, views, ana, bia, far))

    asyncio.run(scenario())


def test_a_person_reads_only_what_was_sent_to_their_supplier(migrated: str, connect: Connect) -> None:
    """The other tests expect nothing to come out: this one shows that something would."""

    async def attack(scene: Scene) -> None:
        for who, item in ((scene.ana, "ITEM-OF-ANA"), (scene.bia, "ITEM-OF-BIA"), (scene.far, "ITEM-OF-GLOBEX")):
            copies = await scene.portal.call(who.tenant, who.person, "SELECT id FROM supplier_portal.copies")
            lines = await scene.portal.call(who.tenant, who.person, "SELECT * FROM supplier_portal.copy_lines")
            assert [row["id"] for row in copies] == [who.copy]
            assert [(row["copy_id"], row["item_code"]) for row in lines] == [(who.copy, item)]

    attacked(migrated, connect, attack)


def test_every_view_refuses_every_attack(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        ana, bia, work, portal = scene.ana, scene.bia, scene.work, scene.portal
        assert await scene.sees(ana) == scene.one
        for tenant, person in (
            (None, "ana"),
            (ana.tenant, None),
            (None, None),
            (ana.tenant, "nobody"),
            (uuid4(), "ana"),
            (scene.far.tenant, "bia"),  # a customer that did not let her in
            (ana.tenant, str(ana.access)),  # the row's id is no account
        ):
            assert await portal.look(tenant, person, scene.views) == scene.nothing, (tenant, person)
        # A level that would go on seeing an access that ended meanwhile.
        assert await scene.sees(ana, isolation="repeatable_read") == scene.nothing
        assert await scene.sees(ana, isolation="serializable") == scene.nothing

        await work.invite(ana.tenant, ana.id, "invited-only")
        assert await portal.look(ana.tenant, "invited-only", scene.views) == scene.nothing

        await work.older(bia.access, timedelta(days=364))
        assert await scene.sees(bia) == scene.one
        await work.older(bia.access, timedelta(days=2))  # its year is over, and nobody has written that down
        assert await scene.sees(bia) == scene.nothing

        await work.run(API, ana.tenant, END_PERSON, ana.access)
        assert await scene.sees(ana) == scene.nothing
        assert await scene.sees(scene.far) == scene.one  # the other customer's access goes on

        await work.run(API, scene.far.tenant, END_SUPPLIER, scene.far.id)
        assert await scene.sees(scene.far) == scene.nothing

    attacked(migrated, connect, attack)


def test_an_end_is_seen_inside_an_open_transaction(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        query = "SELECT count(*) FROM supplier_portal.copy_lines"
        async with scene.portal.connection.transaction():
            await scene.portal.bind(scene.ana.tenant, "ana")
            assert await scene.portal.connection.fetchval(query) == 1
            await scene.work.run(API, scene.ana.tenant, END_PERSON, scene.ana.access)
            assert await scene.portal.connection.fetchval(query) == 0

    attacked(migrated, connect, attack)


def test_a_closing_tenant_shows_nothing(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        await scene.work.admin("UPDATE tenancy.tenants SET status = 'closing' WHERE id = $1", scene.ana.tenant)
        assert await scene.sees(scene.ana) == scene.nothing
        customers = await scene.portal.call(None, "ana", CUSTOMERS)
        assert [row["tenant_id"] for row in customers] == [scene.far.tenant]
        opened = "SELECT supplier_portal.mark_opened($1), supplier_portal.accept()"
        assert tuple((await scene.portal.call(scene.ana.tenant, "ana", opened, scene.ana.copy))[0]) == (False, False)

    attacked(migrated, connect, attack)


def test_a_copy_is_visible_only_while_it_is_open(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        work, ana = scene.work, scene.ana
        share = await work.share(ana.tenant, ana.id)
        copy = await work.prepare(ana.tenant, ana.id, share, "ITEM-NEW")

        async def items() -> list[str]:
            found = await scene.portal.call(ana.tenant, "ana", "SELECT item_code FROM supplier_portal.copy_lines")
            return sorted(row["item_code"] for row in found)

        assert await items() == ["ITEM-OF-ANA"]  # preparing
        await work.run(WORKER, ana.tenant, READY, copy)
        assert await items() == ["ITEM-OF-ANA"]  # ready, and nobody has sent it
        await work.run(API, ana.tenant, SEND, copy)
        assert await items() == ["ITEM-NEW", "ITEM-OF-ANA"]
        await work.run(API, ana.tenant, WITHDRAW, copy)
        assert await items() == ["ITEM-OF-ANA"]
        replaced = "UPDATE suppliers.copies SET status = 'replaced', closed_by = 'a-planner' WHERE id = $1"
        await work.run(API, ana.tenant, replaced, ana.copy)
        assert await items() == []

    attacked(migrated, connect, attack)


def test_a_tenant_changed_inside_a_statement_opens_nothing(migrated: str, connect: Connect) -> None:
    """The door is asked once a statement, and row-level security reads the bound tenant at each scan. Bia has access to
    acme only: a statement that binds globex half-way must not carry acme's answer over to it."""

    async def attack(scene: Scene) -> None:
        acme, globex = scene.bia.tenant, scene.far.tenant
        connection = scene.portal.connection
        for view in scene.views:
            statement = (
                "SELECT v.tenant FROM unnest($1::uuid[]) v(tenant) "  # noqa: S608 - the views come from the catalog
                f"CROSS JOIN LATERAL (SELECT set_config('{TENANT_SETTING}', v.tenant::text, true) AS s OFFSET 0) bound "
                f"CROSS JOIN LATERAL (SELECT * FROM supplier_portal.{view} WHERE bound.s IS NOT NULL OFFSET 0) shown"
            )
            seen = {}
            for name, tenants in (("own first", [acme, globex]), ("other first", [globex, acme])):
                async with connection.transaction():
                    await scene.portal.bind(acme, "bia")
                    for method in ("material", "hashjoin", "mergejoin", "memoize"):  # each tenant gets its own scan
                        await connection.execute(f"SET LOCAL enable_{method} = off")
                    seen[name] = [row["tenant"] for row in await connection.fetch(statement, tenants)]
            assert globex not in seen["own first"] + seen["other first"], view
            assert seen["own first"] == [acme], view  # the statement does read, so it would show the hole

    attacked(migrated, connect, attack)


def test_a_person_changed_inside_a_statement_reads_the_first_ones_rows_at_most(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        statement = (
            "SELECT v.person, shown.item_code FROM unnest($1::text[]) v(person) "  # noqa: S608 - a constant
            f"CROSS JOIN LATERAL (SELECT set_config('{PERSON_SETTING}', v.person, true) AS s OFFSET 0) bound "
            "CROSS JOIN LATERAL (SELECT * FROM supplier_portal.copy_lines WHERE bound.s IS NOT NULL OFFSET 0) shown"
        )
        rows = await scene.portal.call(scene.ana.tenant, "ana", statement, ["ana", "nobody"])
        assert {row["item_code"] for row in rows} <= {"ITEM-OF-ANA"}  # whoever is named, one door and its rows
        rows = await scene.portal.call(scene.ana.tenant, "nobody", statement, ["nobody"])
        assert rows == []

    attacked(migrated, connect, attack)


def test_the_customers_are_those_of_the_person(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        acme, globex, work = scene.ana.tenant, scene.far.tenant, scene.work

        async def customers(person: str | None, tenant: UUID | None = None) -> dict[UUID, bool]:
            rows = await scene.portal.call(tenant, person, CUSTOMERS)
            return {row["tenant_id"]: row["accepted"] for row in rows}

        assert await customers("ana") == {acme: True, globex: True}
        assert await customers("bia") == {acme: True}
        assert await customers("bia", globex) == {acme: True}  # whatever tenant is bound
        assert await customers("nobody") == {} and await customers(None, acme) == {}

        invited = await work.invite(globex, scene.far.id, "bia")
        assert await customers("bia") == {acme: True, globex: False}
        await work.older(invited, timedelta(days=3))  # nobody answered in time
        assert await customers("bia") == {acme: True}
        accepted = await scene.portal.call(globex, "bia", "SELECT supplier_portal.accept() AS yes")
        assert not accepted[0]["yes"]

        async with scene.portal.connection.transaction():  # it leaves the tenant bound as it was
            await scene.portal.bind(acme, "ana")
            await scene.portal.connection.fetch(CUSTOMERS)
            assert await scene.portal.connection.fetchval(f"SELECT current_setting('{TENANT_SETTING}')") == str(acme)

    attacked(migrated, connect, attack)


def test_an_acceptance_is_the_persons_own(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        tenant, work = scene.ana.tenant, scene.work
        access = await work.invite(tenant, scene.ana.id, "carla")
        accept = "SELECT supplier_portal.accept() AS yes"
        assert not (await scene.portal.call(tenant, "nobody", accept))[0]["yes"]
        assert not (await scene.portal.call(None, "carla", accept))[0]["yes"]
        assert await scene.portal.look(tenant, "carla", scene.views) == scene.nothing
        assert (await scene.portal.call(tenant, "carla", accept))[0]["yes"]
        assert (await scene.portal.call(tenant, "carla", accept))[0]["yes"]  # again: she has access, nothing is written
        assert await scene.portal.look(tenant, "carla", scene.views) == scene.one
        events = "SELECT count(*) FROM audit.events WHERE action = 'supplier_person.accepted' AND target_id = $1"
        assert await work.value(API, tenant, events, str(access)) == 1
        for role in (API, IDENTITY):  # nobody accepts for a person
            other = await work.invite(tenant, scene.ana.id, f"for-{role}")
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await work.run(role, tenant, "UPDATE suppliers.people SET accepted_at = now() WHERE id = $1", other)

    attacked(migrated, connect, attack)


def test_an_opening_is_recorded_once_and_only_of_ones_own_copy(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        ana, opened = scene.ana, "SELECT supplier_portal.mark_opened($1) AS yes"
        for copy in (scene.bia.copy, scene.far.copy, uuid4()):
            assert not (await scene.portal.call(ana.tenant, "ana", opened, copy))[0]["yes"]
        assert not (await scene.portal.call(ana.tenant, "nobody", opened, ana.copy))[0]["yes"]
        for _ in range(2):
            assert (await scene.portal.call(ana.tenant, "ana", opened, ana.copy))[0]["yes"]
        assert await scene.work.value(API, ana.tenant, "SELECT count(*) FROM suppliers.copy_openings") == 1
        events = "SELECT string_agg(actor_type || ' ' || actor_id || ' ' || target_id, ',') FROM audit.events "
        events += "WHERE action = 'supplier_copy.opened'"
        assert await scene.work.value(API, ana.tenant, events) == f"supplier_user ana {ana.copy}"
        assert await scene.work.value(API, scene.far.tenant, "SELECT count(*) FROM suppliers.copy_openings") == 0

    attacked(migrated, connect, attack)


def test_the_role_reaches_no_table(migrated: str, connect: Connect) -> None:
    """Asked of the server for every relation and function there is, so a grant to PUBLIC shows too."""

    async def attack(scene: Scene) -> None:
        relations = await scene.portal.connection.fetch(
            """SELECT n.nspname || '.' || c.relname AS name,
                      has_table_privilege(c.oid, 'SELECT') OR has_any_column_privilege(c.oid, 'SELECT') AS reads,
                      has_table_privilege(c.oid, 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
                      OR has_any_column_privilege(c.oid, 'INSERT, UPDATE, REFERENCES') AS writes
               FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
               WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND n.nspname <> 'information_schema'
                 AND n.nspname NOT LIKE 'pg\\_%'"""
        )
        assert len(relations) > 60  # it looked at the whole database
        assert {row["name"] for row in relations if row["reads"]} == {f"supplier_portal.{v}" for v in scene.views}
        assert [row["name"] for row in relations if row["writes"]] == []
        functions = await scene.portal.connection.fetch(
            """SELECT n.nspname || '.' || p.proname AS name FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
               WHERE n.nspname <> 'information_schema' AND n.nspname NOT LIKE 'pg\\_%'
                 AND has_schema_privilege(n.oid, 'USAGE') AND has_function_privilege(p.oid, 'EXECUTE')"""
        )
        names = ("accept", "customers", "mark_opened", "reading")
        assert sorted(row["name"] for row in functions) == [f"supplier_portal.{name}" for name in names]
        for sql in (
            "SELECT * FROM suppliers.people",
            "SELECT * FROM suppliers.directory",
            "SELECT * FROM suppliers.copy_lines",
            "SELECT suppliers.has_customers('ana')",
            "SELECT * FROM planning.plan_versions",
            "SELECT * FROM inventory.recommendations",
            "SELECT * FROM audit.events",
            "SELECT * FROM tenancy.tenants",
            "SELECT * FROM core.due_work",
            "INSERT INTO audit.events (tenant_id) VALUES (gen_random_uuid())",
            "UPDATE supplier_portal.copies SET name = 'x'",
            "DELETE FROM supplier_portal.copy_lines",
            "CREATE OR REPLACE FUNCTION supplier_portal.accept() RETURNS boolean LANGUAGE sql AS 'SELECT true'",
            "CREATE TABLE supplier_portal.mine (id int)",
            "SET LOCAL ROLE horizon_owner",
            "SET LOCAL ROLE api_rt",
            "SET LOCAL session_replication_role = replica",
        ):
            with pytest.raises(asyncpg.PostgresError) as refused:
                await scene.portal.call(scene.ana.tenant, "ana", sql)
            assert isinstance(
                refused.value, asyncpg.InsufficientPrivilegeError | asyncpg.ObjectNotInPrerequisiteStateError
            ), sql

    attacked(migrated, connect, attack)


def test_the_views_show_only_the_listed_columns(migrated: str, connect: Connect) -> None:
    """Reviewed by hand: no id of a person or of the plan, no number of locations, no price, stock or sale."""

    async def attack(scene: Scene) -> None:
        rows = await scene.portal.connection.fetch(
            "SELECT c.relname, a.attname FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid "
            "WHERE c.relnamespace = 'supplier_portal'::regnamespace AND c.relkind = 'v' AND a.attnum > 0 "
            "ORDER BY c.relname, a.attnum"
        )
        shown: dict[str, list[str]] = {}
        for row in rows:
            shown.setdefault(row["relname"], []).append(row["attname"])
        assert shown == {
            "copies": ["id", "name", "by_location", "starts", "lines", "plan_published_at", "sent_at"],
            "copy_lines": [
                *("copy_id", "place", "item_code", "own_code", "description", "unit", "location_code"),
                *("location_name", "quantities"),
            ],
        }

    attacked(migrated, connect, attack)


def test_every_view_asks_the_door_and_only_the_portal_reads_them(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        owner = await connect(OWNER, migrated)
        try:
            views = await owner.fetch(
                "SELECT c.relname AS name, r.rolname AS owner, coalesce(c.reloptions, '{}') AS options, "
                "pg_get_viewdef(c.oid) AS query FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
                "WHERE c.relnamespace = 'supplier_portal'::regnamespace AND c.relkind = 'v'"
            )
            readers = await owner.fetch(
                "SELECT DISTINCT r.rolname FROM pg_roles r CROSS JOIN pg_class c WHERE r.rolname = ANY($1::text[]) "
                "AND c.relnamespace = 'supplier_portal'::regnamespace AND c.relkind = 'v' "
                "AND has_table_privilege(r.oid, c.oid, 'SELECT')",
                list(RUNTIME_ROLES),
            )
        finally:
            await owner.close()
        assert {row["rolname"] for row in readers} == {SUPPLIER}
        assert {view["name"] for view in views} == set(scene.views)
        door = "(tenant_id, supplier_id) = ( SELECT r.tenant_id, r.supplier_id FROM supplier_portal.reading() r"
        for view in views:
            assert view["owner"] == OWNER and "security_barrier=true" in view["options"], view["name"]
            assert "security_invoker=true" not in view["options"], view["name"]
            query = " ".join(view["query"].replace("c.", "").split())
            assert door in query and "status = 'open'::text" in query, query

    attacked(migrated, connect, attack)


def test_the_directory_is_read_by_person_only(migrated: str, connect: Connect) -> None:
    """The one table of tenants beside `core.due_work` whose rows can be read across them: two ids, and by the owner's
    functions, for the person that the transaction names."""

    async def attack(scene: Scene) -> None:
        owner = await connect(OWNER, migrated)
        rows = "SELECT count(*) FROM suppliers.directory"
        try:
            assert await owner.fetchval(rows) == 0
            await owner.execute(f"SET {PERSON_SETTING} = 'ana'")
            assert await owner.fetchval(rows) == 2
            with pytest.raises(asyncpg.InsufficientPrivilegeError):  # read, and not written
                await owner.execute("INSERT INTO suppliers.directory VALUES ($1, 'ana')", uuid4())
            assert await owner.execute("DELETE FROM suppliers.directory") == "DELETE 0"
            for change, undo in (
                ("ALTER TABLE suppliers.directory ADD COLUMN email text", "DROP COLUMN email"),
                ("CREATE POLICY more ON suppliers.directory FOR SELECT USING (true)", None),
            ):
                assert await owner.fetch(UNISOLATED_TENANT_TABLES) == []
                await owner.execute(change)
                assert [row["name"] for row in await owner.fetch(UNISOLATED_TENANT_TABLES)] == [PERSON_DIRECTORY]
                await owner.execute(f"ALTER TABLE suppliers.directory {undo}" if undo else "SELECT 1")
        finally:
            await owner.close()
        for role in RUNTIME_ROLES:
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await scene.work.run(role, scene.ana.tenant, rows, person="ana")

    attacked(migrated, connect, attack)


def test_the_same_policy_elsewhere_is_no_exception(migrated: str, connect: Connect) -> None:
    async def attack(_: Scene) -> None:
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute(
                "CREATE POLICY of_the_person ON suppliers.people FOR SELECT TO horizon_owner "
                f"USING (person_id = NULLIF(current_setting('{PERSON_SETTING}', true), ''))"
            )
            assert [row["name"] for row in await owner.fetch(UNISOLATED_TENANT_TABLES)] == ["suppliers.people"]
        finally:
            await owner.close()

    attacked(migrated, connect, attack)


def test_the_directory_follows_the_people(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        work, ana = scene.work, scene.ana

        async def known(person: str) -> bool:
            sql = "SELECT suppliers.has_customers($1)"
            return bool(await work.value(IDENTITY, ana.tenant, sql, person))

        assert await known("ana") and not await known("nobody")
        await work.run(API, ana.tenant, END_PERSON, ana.access)
        assert await known("ana")  # globex still has her
        await work.run(API, scene.far.tenant, END_PERSON, scene.far.access)
        assert not await known("ana")

    attacked(migrated, connect, attack)


def test_an_access_takes_its_steps_once_and_the_database_writes_the_times(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        tenant = scene.ana.tenant
        owner = await connect(OWNER, migrated)
        try:
            await owner.execute(f"SET {TENANT_SETTING} = '{tenant}'")
            access = uuid4()
            row = await owner.fetchrow(
                "INSERT INTO suppliers.people (tenant_id, id, supplier_id, email, locale, invited_by, person_id, "
                "invited_at, answer_by, accepted_at, ends_at) VALUES ($1, $2, $3, 'x@supplier.example', 'en', 'x', "
                "'dora', '2020-01-01', '2099-01-01', '2020-01-01', '2099-01-01') RETURNING *",
                tenant,
                access,
                scene.ana.id,
            )
            assert row["person_id"] is None and row["accepted_at"] is None
            assert row["answer_by"] - row["invited_at"] == timedelta(days=3)
            assert timedelta(days=365) <= row["ends_at"] - row["invited_at"] <= timedelta(days=366)
            change = "UPDATE suppliers.people SET {} WHERE id = $1"
            await owner.execute(change.format("person_id = 'dora', ends_at = '2099-01-01'"), access)
            assert await owner.fetchval("SELECT ends_at FROM suppliers.people WHERE id = $1", access) == row["ends_at"]
            for wrong in ("person_id = 'eva'", "supplier_id = gen_random_uuid()", "answer_by = '2099-01-01'"):
                with pytest.raises(asyncpg.CheckViolationError):
                    await owner.execute(change.format(wrong), access)
            await owner.execute(change.format("renewed_at = '2099-01-01'"), access)
            renewed = await owner.fetchrow("SELECT renewed_at, ends_at FROM suppliers.people WHERE id = $1", access)
            assert renewed["ends_at"] - renewed["renewed_at"] <= timedelta(days=366)
            await owner.execute(change.format("ended_by = 'x', ended_at = '2020-01-01'"), access)
            ended = await owner.fetchval("SELECT ended_at FROM suppliers.people WHERE id = $1", access)
            assert ended >= row["invited_at"]
            for wrong in ("ended_at = NULL, ended_by = NULL", "renewed_at = now()", "accepted_at = now()"):
                with pytest.raises(asyncpg.CheckViolationError, match="has ended"):
                    await owner.execute(change.format(wrong), access)
            await owner.execute(change.format("email = NULL"), access)  # what is left to do
        finally:
            await owner.close()

    attacked(migrated, connect, attack)


def test_a_copy_goes_one_way_and_does_not_change(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        work, ana = scene.work, scene.ana
        share = await work.share(ana.tenant, ana.id)
        copy = await work.prepare(ana.tenant, ana.id, share, "ITEM-NEW")

        change_copy = "UPDATE suppliers.copies SET {} WHERE id = $1"

        async def refused(role: str, change: str) -> None:
            with pytest.raises((asyncpg.CheckViolationError, asyncpg.InsufficientPrivilegeError)):
                await work.run(role, ana.tenant, change_copy.format(change), copy)

        await refused(API, "status = 'open', sent_by = 'a-planner'")  # nothing to send yet
        await work.run(WORKER, ana.tenant, READY, copy)
        with pytest.raises(asyncpg.InsufficientPrivilegeError):  # the worker writes no line of one that is ready
            await work.run(WORKER, ana.tenant, NEW_LINE.replace("$2, 1", "$2, 2"), ana.tenant, copy, "ITEM-LATE")
        delete = "DELETE FROM suppliers.copy_lines WHERE copy_id = $1"
        assert await work.run(WORKER, ana.tenant, delete, copy) == "DELETE 0"
        await refused(WORKER, "lines = 7")
        await refused(WORKER, "status = 'open'")  # only a planner sends, and says so
        await refused(API, "status = 'open'")
        await work.run(API, ana.tenant, SEND, copy)
        for role, change in (
            (WORKER, "starts = '{2030-01-01}'"),
            (WORKER, "status = 'ready'"),
            (API, "status = 'ready'"),
            (API, "sent_by = 'somebody-else'"),
        ):
            await refused(role, change)
        second = await work.prepare(ana.tenant, ana.id, share, "ITEM-SECOND")
        await work.run(WORKER, ana.tenant, READY, second)
        with pytest.raises(asyncpg.UniqueViolationError):  # one open copy of a share
            await work.run(API, ana.tenant, SEND, second)
        with pytest.raises(asyncpg.UniqueViolationError):  # and one on its way
            await work.prepare(ana.tenant, ana.id, share, "ITEM-THIRD")

        await work.run(API, ana.tenant, WITHDRAW, copy)
        assert await work.run(WORKER, ana.tenant, delete, copy) == "DELETE 0"  # it is kept for 90 days
        old = "UPDATE suppliers.copies SET closed_at = closed_at - interval '91 days' WHERE id = $1"
        await work.admin(old, copy)
        assert await work.run(WORKER, ana.tenant, delete, copy) == "DELETE 1"

    attacked(migrated, connect, attack)


def test_a_copy_is_of_the_supplier_of_its_share(migrated: str, connect: Connect) -> None:
    async def attack(scene: Scene) -> None:
        ana, bia, work = scene.ana, scene.bia, scene.work
        share = await work.share(ana.tenant, ana.id)
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await work.run(API, ana.tenant, NEW_COPY, ana.tenant, uuid4(), share, bia.id)
        with pytest.raises(asyncpg.ForeignKeyViolationError):  # nor of another tenant's
            await work.run(API, ana.tenant, NEW_SHARE, ana.tenant, uuid4(), scene.far.id)

    attacked(migrated, connect, attack)


def test_the_pages_of_the_portal_follow_an_index(migrated: str, connect: Connect) -> None:
    """A copy's page reads its own lines, however many the tenant has."""

    async def attack(scene: Scene) -> None:
        ana = scene.ana
        admin = await connect(ADMIN, migrated)
        try:
            await admin.execute("SET session_replication_role = replica")
            await admin.execute(
                "INSERT INTO suppliers.copy_lines (tenant_id, copy_id, place, item_code, quantities) "
                "SELECT $1, md5(g::text || $2)::uuid, n, 'ITEM', '{1}' FROM generate_series(1, 40) g, "
                "generate_series(1, 1000) n",
                ana.tenant,
                "synthetic",
            )
            await admin.execute(
                "INSERT INTO suppliers.copy_lines (tenant_id, copy_id, place, item_code, quantities) "
                "SELECT $1, $2, n, 'ITEM', '{1}' FROM generate_series(2, 5000) n",
                ana.tenant,
                ana.copy,
            )
            await admin.execute("ANALYZE suppliers.copy_lines")
        finally:
            await admin.close()
        page = (
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT TEXT) SELECT * FROM supplier_portal.copy_lines "
            "WHERE copy_id = $1 AND place > 4000 LIMIT 201"
        )
        plan = "\n".join(row[0] for row in await scene.portal.call(ana.tenant, "ana", page, ana.copy))
        assert "copy_lines_pkey" in plan and "Seq Scan on copy_lines" not in plan, plan
        read = re.search(r"copy_lines_pkey on copy_lines[^\n]*\n.*?shared hit=(\d+)", plan, re.DOTALL)
        assert read is not None and int(read[1]) < 50, plan

    attacked(migrated, connect, attack)
