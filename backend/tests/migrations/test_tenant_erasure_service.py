"""The order of an erasure, what stops it and how it goes on (issue #462, ADR-0028): the service on a migrated throwaway
database, with the other stores in memory. The real stores are in test_tenant_erasure_stack.py. Run `make up` first."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import asyncpg
import pytest
from erasure_support import REFERENCE, Connect, address_rule, closed, later
from test_ingestion import new_tenant, runtime
from test_tenant_closing import ACTOR, Directory, recorded, status

from horizon.core.db_roles import ADMIN, API, OFFBOARD
from horizon.core.http.pagination import PageParams
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.entrypoints import admin as commands
from horizon.entrypoints.scheduler import starters
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application.erasure import BeforeEach
from horizon.modules.tenancy.domain.erasure import Held
from horizon.modules.tenancy.infrastructure import erasures_table

pytestmark = pytest.mark.integration
BEGUN, ERASED = ("tenant.erasure_begun", "test"), ("tenant.erased", "test")


class Broken(Exception):
    """A store that stopped answering."""


@dataclass
class Store:
    name: str
    log: list[str]
    items: int = 3
    refuses: tuple[str, ...] = ()
    fails: list[str] = field(default_factory=list)  # calls that fail, once each
    after: Callable[[], Awaitable[None]] | None = None  # runs after each piece went
    forgotten: int = 0
    left: tuple[str, ...] = ()  # what `held` does not count
    refill: int = 0  # written again right after the store was emptied, once

    def _call(self, name: str) -> None:
        if name in self.fails:
            self.fails.remove(name)
            raise Broken(f"{self.name} does not answer")

    async def refusals(self) -> Sequence[str]:
        self._call("refusals")
        return self.refuses

    async def traces(self) -> Sequence[str]:
        return self.left

    async def forget(self) -> None:
        self.forgotten += 1

    async def held(self) -> Held:
        self._call("held")
        return {"things": self.items}

    async def erase(self, before_each: BeforeEach) -> int:
        self.log.append(self.name)
        gone = 0
        while self.items:
            await before_each()
            self.items -= 1
            gone += 1
            if self.after is not None:
                await self.after()
            self._call("erase")
        self.items, self.refill = self.refill, 0
        return gone


@dataclass
class Workflows:
    log: list[str]
    running: list[str] = field(default_factory=lambda: ["daily-audit"])
    fails: bool = False
    restarts: list[str] = field(default_factory=list)  # started again right after the others were ended

    async def open(self) -> Sequence[str]:
        return self.running

    async def terminate(self) -> int:
        self.log.append("workflows")
        if self.fails:
            self.fails = False
            raise Broken("temporal does not answer")
        ended, self.running, self.restarts = len(self.running), self.restarts, []
        return ended


class Members(Directory):
    """The members' directory, with what an erasure needs."""

    linked = False
    managed: frozenset[UUID] = frozenset()
    joins: str | None = None  # the address of a user who joins every organization once the first account is deleted

    async def has_identity_provider(self, organization_id: str) -> bool:
        return self.linked

    async def is_managed(self, organization_id: str, user_id: UUID) -> bool:
        return user_id in self.managed

    async def delete_account(self, user_id: UUID) -> None:
        self._call("delete_account")
        self.users.pop(user_id, None)
        if self.joins is not None:
            self.user(self.joins, *self.organizations)
            self.joins = None

    async def delete(self, organization_id: str) -> None:
        self.organizations = {tenant: each for tenant, each in self.organizations.items() if each.id != organization_id}


@dataclass
class Case:
    """A tenant `acme`, closed 15 days ago, beside `globex`."""

    offboard: UnitOfWork
    api: UnitOfWork
    admin: asyncpg.Connection
    acme: TenantContext
    globex: TenantContext
    closing: UUID
    directory: Members
    log: list[str]
    workflows: Workflows
    clickhouse: Store
    lake: Store

    @property
    def stores(self) -> list[tenancy.ErasedStore]:
        async def known_users() -> list[UUID]:
            return await tenancy.known_users(self.offboard, self.acme)

        return [self.clickhouse, self.lake, tenancy.IdentityStore(self.directory, self.acme.tenant_id, known_users)]

    async def erase(self, **given: object) -> tenancy.Erased:
        named = {"slug": "acme", "reference": REFERENCE, "closing_id": self.closing} | given
        return await tenancy.erase_tenant(
            self.offboard,
            self.acme,
            **named,  # type: ignore[arg-type]
            actor=ACTOR,
            stores=self.stores,
            workflows=self.workflows,
            allowed=["daily-audit"],
        )

    async def preview(self) -> tenancy.ErasurePreview:
        return await tenancy.preview_erasure(
            self.offboard, self.acme, stores=self.stores, workflows=self.workflows, allowed=["daily-audit"]
        )

    async def refused(self, match: str, **given: object) -> None:
        """Refused, with nothing begun and nothing erased."""
        with pytest.raises((tenancy.ErasureRefused, Broken), match=match):
            await self.erase(**given)
        assert await status(self.api, self.acme) == "closing"
        assert (self.clickhouse.items, self.lake.items, self.log) == (3, 3, [])

    async def rows(self) -> int:
        return int(await self.admin.fetchval("SELECT count(*) FROM billing.subscriptions"))


def on_a_closed_tenant(
    tenants: list[TenantContext],
    connect: Connect,
    database: str,
    scenario: Callable[[Case], Awaitable[None]],
    days_ago: int = 15,
) -> None:
    async def main() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        admin = await connect(ADMIN, database)
        try:
            closing = await closed(admin, acme.tenant_id, "acme", days_ago=days_ago)
            for tenant in (acme, globex):
                await admin.execute(
                    "INSERT INTO billing.subscriptions (tenant_id, plan) VALUES ($1, 'essencial')", tenant.tenant_id
                )
            directory = Members(acme.tenant_id, globex.tenant_id)
            await directory.enable_organization(f"kc-{acme.tenant_id}", enabled=False)
            directory.user("a@acme.test", acme.tenant_id)
            directory.user("both@acme.test", acme.tenant_id, globex.tenant_id)
            directory.user("g@globex.test", globex.tenant_id)
            log: list[str] = []
            async with runtime(OFFBOARD) as (offboard, _), runtime(API) as (api, _):
                await scenario(
                    Case(
                        offboard,
                        api,
                        admin,
                        acme,
                        globex,
                        closing,
                        directory,
                        log,
                        Workflows(log),
                        Store("clickhouse", log),
                        Store("lake", log),
                    )
                )
        finally:
            await admin.close()

    asyncio.run(main())


def test_the_stores_go_in_order_and_the_users_of_another_tenant_stay(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        found = await case.preview()
        assert found.refusals == () and found.closing is not None and found.closing.id == case.closing
        assert found.held["identity_provider"] == {"organizations": 1, "users": 1, "users_of_other_tenants": 1}
        assert found.held["postgresql"]["billing.subscriptions"] == 1
        assert await status(case.api, case.acme) == "closing"  # it changed nothing

        done = await case.erase()

        assert case.log == ["workflows", "clickhouse", "lake"]
        assert done.now == {
            "workflows": 1,
            "clickhouse": 3,
            "lake": 3,
            "identity_provider": 3,
            "postgresql": 2,  # the plan and its history
        }
        assert done.erasure.erased_at is not None
        assert done.erasure.held["clickhouse"] == {"things": 3}
        assert {user.email for user in case.directory.users.values()} == {"both@acme.test", "g@globex.test"}
        assert case.directory.of("both@acme.test").organizations == {f"kc-{case.globex.tenant_id}"}
        assert set(case.directory.organizations) == {case.globex.tenant_id}
        assert (await case.rows(), await status(case.api, case.acme)) == (1, "erasing")
        assert (await status(case.api, case.globex), await recorded(case.api, case.globex)) == ("active", [])
        assert await recorded(case.api, case.acme) == [BEGUN, ERASED]

    on_a_closed_tenant(tenants, connect, migrated, scenario)


@pytest.mark.parametrize("stop", ["workflows", "clickhouse", "lake", "identity_provider", "postgresql", "look"])
def test_a_stop_at_any_step_is_completed_by_the_same_command(
    migrated: str, connect: Connect, tenants: list[TenantContext], stop: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(case: Case) -> None:
        case.workflows.fails = stop == "workflows"
        if stop in ("clickhouse", "lake"):
            getattr(case, stop).fails.append("erase")
        if stop == "identity_provider":
            case.directory.fail.append("delete_account")
        broken = {"postgresql": "erase_batch", "look": "end_look"}.get(stop)
        with monkeypatch.context() as patch:
            if broken is not None:

                async def fail(*_: object, **__: object) -> int:
                    raise Broken

                patch.setattr(erasures_table, broken, fail)
            with pytest.raises((Broken, tenancy.IdentityProviderUnavailable)):
                await case.erase()
        assert await status(case.api, case.acme) == "erasing"
        with pytest.raises(tenancy.ErasureRefused, match="not both this tenant's"):
            await case.erase(slug="globex")

        done = await case.erase()

        assert done.erasure.erased_at is not None
        assert done.erasure.held["clickhouse"] == {"things": 3}  # as counted when it began
        assert (case.clickhouse.items, case.lake.items, await case.rows()) == (0, 0, 1)
        assert set(case.directory.organizations) == {case.globex.tenant_id}
        assert await recorded(case.api, case.acme) == [BEGUN, ERASED]

    on_a_closed_tenant(tenants, connect, migrated, scenario)


def test_nothing_begins_while_something_is_in_the_way_or_cannot_be_checked(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        wrong = "not both this tenant's"
        await case.refused(wrong, slug="globex")
        await case.refused(wrong, reference="REQ-2")
        await case.refused("not the one this tenant is in", closing_id=uuid4())

        for store in (case.clickhouse, case.lake):
            for call in ("refusals", "held"):
                store.fails.append(call)
                await case.refused("does not answer")
                store.fails.append(call)
                assert any(f"{store.name} could not be checked" in each for each in (await case.preview()).refusals)
        case.clickhouse.refuses = ("not now",)
        await case.refused("not now")
        case.clickhouse.refuses = ()

        case.workflows.running = ["daily-audit", "forecast-run"]
        await case.refused("still open: forecast-run")
        case.workflows.running = []

        organization = f"kc-{case.acme.tenant_id}"
        await case.directory.enable_organization(organization, enabled=True)
        await case.refused("run tenant-close again")
        await case.directory.enable_organization(organization, enabled=False)
        case.directory.linked = True
        await case.refused("identity provider is linked")
        case.directory.linked = False
        case.directory.managed = frozenset({case.directory.of("both@acme.test").id})
        await case.refused("would delete them")
        case.directory.managed = frozenset()

        await case.admin.execute(
            "INSERT INTO tenancy.retention_holds (tenant_id, reference) VALUES ($1, 'CASE-1')", case.acme.tenant_id
        )
        await case.refused("on hold")
        assert "the tenant is on hold" in (await case.preview()).refusals
        await case.admin.execute("DELETE FROM tenancy.retention_holds")
        left_before = case.directory.user("left@acme.test")  # in no organization any more
        async with case.offboard.transaction(case.acme) as connection:
            target = ("user", left_before.id)
            await audit.record(connection, case.acme.tenant_id, ACTOR, "member.removed", target=target)
        await case.refused(f"user {left_before.id} left the tenant before")
        await case.directory.delete_account(left_before.id)
        kept = case.directory.organizations.pop(case.acme.tenant_id)
        await case.refused("no organization")
        case.directory.organizations[case.acme.tenant_id] = kept
        assert (await case.preview()).refusals == ()
        assert await recorded(case.api, case.acme) == [("member.removed", "test")]

    on_a_closed_tenant(tenants, connect, migrated, scenario)


@pytest.mark.parametrize("late", ["clickhouse", "lake", "workflow", "member", "enabled"])
def test_what_comes_back_during_an_erasure_is_not_reported_as_gone(
    migrated: str, connect: Connect, tenants: list[TenantContext], late: str
) -> None:
    async def scenario(case: Case) -> None:
        async def enable() -> None:
            await case.directory.enable_organization(f"kc-{case.acme.tenant_id}", enabled=True)

        if late in ("clickhouse", "lake"):
            getattr(case, late).refill = 1
        elif late == "workflow":
            case.workflows.restarts = ["forecast-run"]
        elif late == "member":
            case.directory.joins = "late@acme.test"
        else:
            case.lake.after = enable
        match = {
            "workflow": "workflow of the tenant was started",
            "member": "has members again",
            "enabled": "enabled again",
        }.get(late, f"{late} has something of the tenant again")
        with pytest.raises(tenancy.ErasureRefused, match=match):
            await case.erase()
        assert await case.admin.fetchval("SELECT erased_at FROM tenancy.erasures") is None

        case.lake.after = None
        await case.directory.enable_organization(f"kc-{case.acme.tenant_id}", enabled=False)
        assert (await case.erase()).erasure.erased_at is not None

    on_a_closed_tenant(tenants, connect, migrated, scenario)


def test_the_preview_and_the_command_agree_on_the_waiting_period(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        [reason] = (await case.preview()).refusals
        assert reason.startswith("the waiting period ends at")
        await case.refused(reason)
        with pytest.raises(tenancy.ErasureRefused, match="not closed"):
            await tenancy.erase_tenant(
                case.offboard,
                case.globex,
                slug="globex",
                reference=REFERENCE,
                closing_id=case.closing,
                actor=ACTOR,
                stores=[],
                workflows=case.workflows,
                allowed=[],
            )

    on_a_closed_tenant(tenants, connect, migrated, scenario, days_ago=13)


def test_a_hold_made_meanwhile_stops_the_next_piece(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        async def hold() -> None:
            await tenancy.hold_retention(case.api, case.acme, "CASE-1", actor=ACTOR)

        case.clickhouse.after = hold
        with pytest.raises(tenancy.ErasureRefused, match="on hold"):
            await case.erase()
        assert (case.clickhouse.items, case.lake.items, await case.rows()) == (2, 3, 2)
        case.log.clear()
        with pytest.raises(tenancy.ErasureRefused, match="on hold"):
            await case.erase()
        assert case.log == []  # it asks before the first step too

        case.clickhouse.after = None
        await tenancy.release_retention(case.api, case.acme, actor=ACTOR)
        assert (await case.erase()).erasure.erased_at is not None

    on_a_closed_tenant(tenants, connect, migrated, scenario)


def test_a_later_look_finds_what_was_written_and_dates_it_again(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        first = (await case.erase()).erasure
        again = await case.erase()
        assert (again.now, again.erasure) == ({}, first)

        case.lake.items = 1
        found = await case.erase()
        assert found.now == {"lake": 1}
        assert first.erased_at is not None and found.erasure.erased_at is not None
        assert found.erasure.found_at > first.erased_at
        assert found.erasure.erased_at > found.erasure.found_at
        assert found.erasure.erased_at - first.erased_at < timedelta(minutes=5)
        assert await recorded(case.api, case.acme) == [BEGUN, ERASED, ERASED]

    on_a_closed_tenant(tenants, connect, migrated, scenario)


def test_an_erased_tenant_takes_no_more_writes_of_operators(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(case: Case) -> None:
        await tenancy.refuse_erased(case.api, case.acme)  # closed: its audit still runs
        await case.erase()
        with pytest.raises(tenancy.TenantErased):
            await tenancy.refuse_erased(case.api, case.acme)
        await tenancy.refuse_erased(case.api, case.globex)

        settings, acme = load_settings(), case.acme.tenant_id
        for command in (
            commands._set_plan(settings, acme, "enterprise", None, None),
            commands._enroll(settings, [acme]),
            commands._enroll_retention(settings, [acme]),
            commands._enroll_audit(settings, [acme]),
            commands._enroll_members_sync(settings, [acme]),
            commands._redrive_outbox(settings, acme, None),
            commands._redrive(settings, acme, uuid4()),
            commands._refuse_erased(settings, [acme]),  # clickhouse-identities
        ):
            with pytest.raises(tenancy.TenantErased):
                await command
        assert await case.rows() == 1
        kinds = await case.admin.fetch("SELECT kind FROM core.due_work WHERE tenant_id = $1", acme)
        assert [row["kind"] for row in kinds] == [tenancy.ERASED_RECORDS_KIND]

    on_a_closed_tenant(tenants, connect, migrated, scenario)


@dataclass
class Locked:
    """The locked certificates, in memory."""

    kept: dict[str, bytes] = field(default_factory=dict)

    async def keep(self, tenant_id: UUID, sha256: str, body: bytes) -> None:
        self.kept[sha256] = body

    async def read(self, tenant_id: UUID, sha256: str) -> bytes:
        return self.kept[sha256]


async def certify(case: Case, locked: Locked, **given: str) -> tenancy.Certificate:
    named = {"slug": "acme", "reference": REFERENCE} | given
    return await tenancy.certify_tenant(
        case.offboard,
        case.acme,
        **named,
        actor=ACTOR,
        stores=case.stores,
        workflows=case.workflows,
        certificates=locked,
    )


def test_the_certificate_says_what_went_and_what_stays(
    migrated: str, connect: Connect, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario(case: Case) -> None:
        locked = Locked()
        with pytest.raises(tenancy.ErasureRefused):
            await certify(case, locked)  # nothing was erased
        await case.erase()
        await later(case.admin, case.acme.tenant_id, 8)
        await case.admin.execute("DROP FUNCTION IF EXISTS audit.address_retention()")  # as before #498
        with pytest.raises(tenancy.ErasureRefused, match="addresses and browsers of the audit log after 6 months"):
            await certify(case, locked)
        assert locked.kept == {}
        await address_rule(case.admin)

        for store in (case.clickhouse, case.lake):
            store.items = 1
            with pytest.raises(tenancy.ErasureRefused, match=f"{store.name} has something"):
                await certify(case, locked)
            store.items, store.left = 0, ("an old version",)
            with pytest.raises(tenancy.ErasureRefused, match="an old version"):
                await certify(case, locked)
            store.left = ()
        case.workflows.running = ["daily-audit"]
        with pytest.raises(tenancy.ErasureRefused, match="workflow"):
            await certify(case, locked)
        case.workflows.running = []
        with pytest.raises(tenancy.ErasureRefused, match="not both"):
            await certify(case, locked, slug="globex")
        assert (locked.kept, await status(case.api, case.acme)) == ({}, "erasing")

        # A document is locked and the database does not learn it: it counts for nothing, and the next one says what is
        # true by then, a hold made since too.
        with monkeypatch.context() as patch:

            async def fail(*_: object, **__: object) -> datetime:
                raise Broken

            patch.setattr(erasures_table, "certify", fail)
            with pytest.raises(Broken):
                await certify(case, locked)
        [stale] = locked.kept
        assert case.clickhouse.forgotten == 0
        await tenancy.hold_retention(case.api, case.acme, "CASE-1", actor=ACTOR)
        issued = await certify(case, locked)
        assert set(locked.kept) == {stale, issued.sha256} and stale != issued.sha256
        assert json.loads(locked.kept[stale])["kept_longer_by_the_hold"] is None
        assert case.clickhouse.forgotten == 1
        assert (await certify(case, locked)).sha256 == issued.sha256  # given again
        with pytest.raises(tenancy.ErasureRefused, match="not both"):
            await certify(case, locked, reference="REQ-2")
        with pytest.raises(tenancy.ErasureRefused, match="certificate was issued"):
            await case.erase()

        said = json.loads(issued.body)
        assert said["tenant"] == {"id": str(case.acme.tenant_id), "slug": "acme", "name": "Acme"}
        assert said["held_when_it_began"]["clickhouse"] == {"things": 3}
        assert said["held_when_it_began"]["postgresql"]["billing.subscriptions"] == 1
        kept = {each["what"]: each for each in said["kept"]}
        assert set(kept) == {
            "audit.events",
            "core.due_work",
            "tenancy.closings",
            "tenancy.erasures",
            "tenancy.retention_holds",
        }
        assert said["kept_longer_by_the_hold"] == "CASE-1"
        now = datetime.now(UTC)
        assert kept["audit.events"]["until"] >= f"{now.year + 5}-{now.month:02d}-28"
        assert said["backups_until"] == (now - timedelta(days=8) + timedelta(days=36)).date().isoformat()
        assert said["does_not_prove"]
        text = issued.for_the_customer
        assert "CERTIFICADO DE ELIMINAÇÃO DE DADOS" in text and issued.sha256 in text
        assert "contas excluídas: 1" in text and "outros clientes, só desvinculadas: 1" in text
        assert "users" not in text and "organizations" not in text
        assert "billing.subscriptions: 1" in text and "Registro de auditoria" in text

        found, _ = await audit.list_events(case.api, case.acme, audit.EventFilter(), PageParams(limit=1, cursor=None))
        assert (found[0].action, found[0].details["sha256"]) == ("tenant.erasure_certified", issued.sha256)
        locked.kept = dict.fromkeys(locked.kept, b"{}")
        with pytest.raises(tenancy.ErasureRefused, match="tampering"):
            await certify(case, locked)

        # The scheduler looks each month at what is kept, and starts no workflow for it.
        kinds = starters(case.api, cast(Any, None), cast(Any, None))
        start = kinds[tenancy.ERASED_RECORDS_KIND]
        due = await start(case.acme, "records", now, now)
        assert due is not None and (due.day, due.month) == (1, now.month % 12 + 1)

    on_a_closed_tenant(tenants, connect, migrated, scenario)
