"""Who comes in for a supplier and who goes out (issue #145, ADR-0036): the customer's API, the identity worker's code
and the portal's side of the database, each as its own role. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from console_support import work_as
from members_support import InMemoryDirectory, User
from supplier_attacks import Connect
from supplier_support import Company, InMemoryAccounts, customers, refused, with_companies

from horizon.core.db_roles import API, OFFBOARD, SUBJECT
from horizon.core.operator import operator_context
from horizon.core.tenancy import TenantContext
from horizon.modules.audit.api import Actor
from horizon.modules.suppliers.api import SupplierAccountStore
from horizon.modules.suppliers.domain.suppliers import Person
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.api import IdentityProviderUnavailable

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

BIA, RUI = "bia@supplier.example", "rui@supplier.example"


def test_an_invited_person_accepts_and_reads(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        supplier = await acme.supplier()
        assert (await acme.invite(supplier, "Bia@Supplier.example")).json()["state"] == "inviting"
        access = (await acme.ask("GET", f"/suppliers/{supplier}/people")).json()["items"][0]["id"]
        assert await acme.work() is False  # nothing is left
        person = str(acme.accounts.by_email[BIA])
        assert acme.accounts.mailed == [UUID(person)]
        assert await acme.people(supplier) == {BIA: "invited"}

        assert await customers(person) == {"Acme": False}
        assert await acme.reads(person) == []
        assert await acme.accept(person)
        assert await customers(person) == {"Acme": True}
        assert await acme.people(supplier) == {BIA: "active"}
        assert await acme.log(access) == ["supplier_person.invited", "supplier_person.accepted"]
        await acme.tick()  # it says when the access ends: no workflow is started for nothing
        refused(await acme.invite(supplier, BIA), 409, "supplier_person_exists")

    with_companies(migrated, connect, tenants, scenario)


def test_an_ended_person_is_refused_at_the_next_request(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        supplier = await acme.supplier()
        access, person = await acme.joined(supplier, BIA)
        acme.accounts.down = True  # an end does not wait for the identity provider
        assert (await acme.ask("POST", f"/suppliers/{supplier}/people/{access}:end")).status_code == 204
        assert await customers(person) == {}
        assert not await acme.accept(person)
        assert await acme.work() is False and acme.accounts.by_email
        acme.accounts.down = False
        await acme.rest()
        await acme.work()
        assert acme.accounts.by_email == {}
        assert await acme.people(supplier) == {None: "ended"}  # and the address is forgotten
        refused(await acme.ask("POST", f"/suppliers/{supplier}/people/{access}:end"), 404, "supplier_person_not_found")
        _, again = await acme.joined(supplier, BIA)  # another access, and another account
        assert again != person and await customers(again) == {"Acme": True}

    with_companies(migrated, connect, tenants, scenario)


def test_ending_a_supplier_ends_its_people(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        one, other = await acme.supplier("S-1"), await acme.supplier("S-2")
        _, bia = await acme.joined(one, BIA)
        _, rui = await acme.joined(other, "rui@supplier.example")
        assert (await acme.ask("POST", f"/suppliers/{one}:end")).status_code == 204
        assert (await customers(bia), await customers(rui)) == ({}, {"Acme": True})
        await acme.work()
        assert set(acme.accounts.by_email) == {"rui@supplier.example"}
        refused(await acme.invite(one, "leo@supplier.example"), 404, "supplier_not_found")
        assert (await acme.ask("GET", "/suppliers")).json()["items"][0]["id"] == other
        await acme.supplier("s-1")  # its code is free again

    with_companies(migrated, connect, tenants, scenario)


def test_access_ends_after_its_last_day(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        supplier = await acme.supplier()
        access, person = await acme.joined(supplier, BIA)
        invitation, waiting = await acme.invited(supplier, "rui@supplier.example")
        renewed, kept = await acme.joined(supplier, "leo@supplier.example")
        for each in (access, renewed):
            await acme.sql.older(UUID(each), timedelta(days=364))
        assert await customers(person) == {"Acme": True}
        assert (await acme.ask("POST", f"/suppliers/{supplier}/people/{renewed}:renew")).status_code == 200
        for each in (access, renewed):
            await acme.sql.older(UUID(each), timedelta(days=2))
        await acme.sql.older(UUID(invitation), timedelta(days=4))
        # Refused by the clock, before anybody writes it down.
        assert await acme.people(supplier) == {
            BIA: "ended",
            "rui@supplier.example": "ended",
            "leo@supplier.example": "active",
        }
        assert (await customers(person), await customers(waiting)) == ({}, {})
        assert not await acme.accept(waiting)
        renew = f"/suppliers/{supplier}/people/{access}:renew"
        refused(await acme.ask("POST", renew), 404, "supplier_person_not_found")
        await acme.work()
        assert acme.accounts.by_email == {"leo@supplier.example": UUID(kept)}
        assert (await acme.log(access))[-1] == "supplier_person.ended"

    with_companies(migrated, connect, tenants, scenario)


def test_a_closing_tenant_shows_nothing(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        _, person = await acme.joined(await acme.supplier(), BIA)
        await globex.joined(await globex.supplier(), BIA)
        closed = "UPDATE tenancy.tenants SET status = 'closing' WHERE id = $1"
        await acme.sql.admin(closed, acme.context.tenant_id)
        assert await customers(person) == {"Globex": True}
        assert not await acme.accept(person)

    with_companies(migrated, connect, tenants, scenario)


def test_an_address_of_the_company_is_refused(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        await acme.sql.admin(
            "INSERT INTO tenancy.members (tenant_id, id, user_id, email, roles, state) "
            "VALUES ($1, $2, 'user-leo', 'leo@example.test', '{viewer}', 'active')",
            acme.context.tenant_id,
            uuid4(),
        )
        await acme.sql.admin(
            "INSERT INTO tenancy.sso_domains (tenant_id, id, name, state, token) "
            "VALUES ($1, $2, 'acme.example', 'proven', $4), ($1, $3, 'claimed.example', 'pending', $5)",
            acme.context.tenant_id,
            uuid4(),
            uuid4(),
            *(uuid4().hex for _ in range(2)),
        )
        here, there = await acme.supplier(), await globex.supplier()
        for email in ("Leo@example.test", "someone@Acme.example"):
            refused(await acme.invite(here, email), 422, "supplier_address_not_possible")
            assert (await globex.invite(there, email)).status_code == 202  # nobody of theirs
        # A name that the tenant only claims says nothing, and neither does a name below a proven one.
        for email in ("someone@claimed.example", "someone@parts.acme.example"):
            assert (await acme.invite(here, email)).status_code == 202

    with_companies(migrated, connect, tenants, scenario)


def test_the_answer_does_not_say_that_an_account_exists(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        await acme.joined(await acme.supplier(), BIA)
        supplier = await globex.supplier()
        answers = [await globex.invite(supplier, email) for email in (BIA, "new@supplier.example")]
        for shown in ("inviting", "invited"):
            listed = (await globex.ask("GET", f"/suppliers/{supplier}/people")).json()["items"]
            assert [each["state"] for each in listed] == [shown] * 2
            assert set(listed[0]) == set(listed[1]) == set(answers[0].json())
            await globex.work()

    with_companies(migrated, connect, tenants, scenario)


def test_one_person_has_two_customers(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        _, person = await acme.joined(await acme.supplier(), BIA)
        _, same = await globex.invited(await globex.supplier(), BIA)
        assert person == same
        assert await customers(person) == {"Acme": True, "Globex": False}

    with_companies(migrated, connect, tenants, scenario)


def test_the_account_goes_with_the_last_customer(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        here, there = await acme.supplier(), await globex.supplier()
        (one, person), (other, _) = await acme.joined(here, BIA), await globex.joined(there, BIA)
        assert (await acme.ask("POST", f"/suppliers/{here}/people/{one}:end")).status_code == 204
        await acme.work()
        assert await acme.people(here) == {None: "ended"}
        assert acme.accounts.by_email == {BIA: UUID(person)}
        assert (await globex.ask("POST", f"/suppliers/{there}/people/{other}:end")).status_code == 204
        await globex.work()
        assert acme.accounts.by_email == {}

    with_companies(migrated, connect, tenants, scenario)


def test_an_address_that_no_account_takes_ends_the_invitation(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        supplier = await acme.supplier()
        acme.accounts.refused.add(BIA)
        access = (await acme.invite(supplier, BIA)).json()["id"]
        await acme.work()
        assert await acme.people(supplier) == {None: "failed"}
        assert await acme.log(access) == ["supplier_person.invited", "supplier_person.failed"]

    with_companies(migrated, connect, tenants, scenario)


class Realm(InMemoryDirectory):
    """The suppliers' realm to an operator's command, on the accounts that the identity worker made."""

    def __init__(self, accounts: InMemoryAccounts, *tenants: UUID) -> None:
        super().__init__(*tenants)
        self.accounts = accounts
        for email, id_ in accounts.by_email.items():
            self.users[id_] = User(id_, email)

    async def tenant_organizations(self) -> list[tenancy.Organization]:
        return list(self.organizations.values())

    async def account_data(self, user_id: UUID) -> dict[str, object]:
        return {"email": self._user(user_id).email}

    async def correct_account(self, user_id: UUID, correction: tenancy.Correction) -> None:
        assert correction.email is not None
        self._user(user_id).email = correction.email

    async def delete_account(self, user_id: UUID) -> None:
        self.users.pop(user_id, None)
        await self.accounts.delete_account(user_id)


def test_a_suppliers_person_gets_corrects_and_deletes_their_data(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        here, there = await acme.supplier(), await globex.supplier()
        (access, person), _ = await acme.joined(here, BIA), await globex.joined(there, BIA)
        await acme.joined(here, "rui@supplier.example")
        both = [each.context.tenant_id for each in (acme, globex)]
        realm = Realm(acme.accounts, *both)
        of = {"user_id": UUID(person), "reference": "DSR-1", "actor": Actor.operator("test")}
        how = {"directory": realm, "contexts": operator_context, "of_suppliers": True}

        async def wait(_: float) -> None: ...

        # The same address as a customer's user, whom only the company's directory knows: another realm's request.
        other = "INSERT INTO tenancy.scim_users (tenant_id, id, user_name, address, email, active) VALUES "
        await acme.sql.admin(other + "($1, $2, $3, $3, $3, true)", globex.context.tenant_id, uuid4(), BIA)

        async with work_as(SUBJECT) as work:
            found = (await tenancy.export_user(work, **of, **how)).document["tenants"]
            assert sorted(each["tenant_id"] for each in found) == sorted(both)
            shown = str(found)
            assert "SCIM" not in shown
            assert BIA in shown and access in shown and "rui@" not in shown and "user-ana" not in shown

            def corrected(email: str) -> Any:  # noqa: ANN401
                return tenancy.correct_user(work, **of, **how, correction=tenancy.correction_of({"email": email}))

            with pytest.raises(tenancy.AddressTaken):
                await corrected("rui@supplier.example")
            assert sorted(await corrected("bia@another.example")) == sorted(both)
            assert "bia@another.example" in await acme.people(here)
            assert await customers(person) == {"Acme": True, "Globex": True}

            ways = {"email": "bia@another.example", "leave_without_admin": False, "pause": wait}
            done = await tenancy.delete_user(work, **of, **how, **ways)
        assert sorted(done.tenants) == sorted(both) and done.cleared == 2
        assert await customers(person) == {} and person not in map(str, realm.users)
        assert await acme.people(here) == {None: "ended", "rui@supplier.example": "active"}
        assert await acme.work() is False  # nothing is left to the identity worker
        kept = "SELECT id FROM tenancy.scim_users WHERE tenant_id = $1"
        assert await acme.sql.admin(kept, globex.context.tenant_id) == "SELECT 1"

    with_companies(migrated, connect, tenants, scenario)


def test_an_erased_tenant_takes_the_accounts_that_nobody_else_let_in(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        here = await acme.supplier()
        await acme.joined(here, BIA)
        await acme.joined(here, "rui@supplier.example")
        await globex.joined(await globex.supplier(), BIA)

        async def go_on() -> None: ...

        async with work_as(OFFBOARD) as work:
            blind = SupplierAccountStore(work, acme.context, None)
            assert len(await blind.refusals()) == 1  # an erasure never leaves a store out
            store = SupplierAccountStore(work, acme.context, acme.accounts)
            assert (await store.refusals(), await store.held()) == ([], {"people": 2})
            with pytest.raises(tenancy.ErasureRefused):  # nor one that goes on
                await blind.erase(go_on)
            assert await store.held() == {"people": 2}
            assert await store.erase(go_on) == 2
            assert (await store.held(), await store.erase(go_on), await store.traces()) == ({"people": 0}, 0, [])
            assert (await blind.refusals()) == []
        assert set(acme.accounts.by_email) == {BIA}

    with_companies(migrated, connect, tenants, scenario)


def test_the_limits_hold(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        supplier = await acme.supplier()
        refused(await acme.ask("POST", "/suppliers", {"code": "s-1", "name": "x"}), 409, "supplier_code_taken")
        fill = "INSERT INTO suppliers.{} SELECT $1, gen_random_uuid(), {} FROM generate_series(2, {}) AS n"
        people = fill.format("people (tenant_id, id, supplier_id, email, locale, invited_by)", "$2, {}, 'en', 'x'", 20)
        people = people.replace("{}", "n || '@supplier.example'")
        await acme.sql.run(API, acme.context.tenant_id, people, acme.context.tenant_id, UUID(supplier))
        assert (await acme.invite(supplier, BIA)).status_code == 202  # the 20th
        refused(await acme.invite(supplier, "rui@supplier.example"), 409, "supplier_limit_reached")
        many = fill.format("suppliers (tenant_id, id, code, name, created_by)", "'S-' || n, 'x', 'x'", 500)
        await acme.sql.run(API, acme.context.tenant_id, many, acme.context.tenant_id)
        refused(await acme.ask("POST", "/suppliers", {"code": "S-501", "name": "x"}), 409, "supplier_limit_reached")

    with_companies(migrated, connect, tenants, scenario)


def test_letting_people_in_and_choosing_what_they_see_are_two_permissions(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        supplier = await acme.supplier()
        people = f"/suppliers/{supplier}/people"
        for role in ("supply-planner", "viewer", "planning-admin", "contributor"):
            assert (await acme.ask("GET", people, None, role)).status_code == 403  # their addresses
            assert (await acme.ask("POST", people, {"email": BIA}, role)).status_code == 403
            assert (await acme.ask("GET", f"/suppliers/{supplier}", None, role)).status_code == 200
        for role in ("tenant-admin", "viewer", "demand-planner"):
            answer = await acme.ask("POST", "/supplier-copies", {"share_ids": [supplier]}, role)
            assert answer.status_code == 403, role
        assert (await globex.ask("GET", f"/suppliers/{supplier}")).status_code == 404

    with_companies(migrated, connect, tenants, scenario)


def test_a_person_whose_step_fails_holds_up_nobody(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        supplier = await acme.supplier()
        acme.accounts.unmailable.add(BIA)
        await acme.invite(supplier, BIA)
        await acme.invite(supplier, RUI)
        assert await acme.work() is False
        assert await acme.people(supplier) == {BIA: "inviting", RUI: "invited"}
        acme.accounts.unmailable.clear()
        assert await acme.work() is False and len(acme.accounts.mailed) == 1  # not yet
        await acme.rest()
        await acme.work()
        assert (await acme.people(supplier))[BIA] == "invited"

    with_companies(migrated, connect, tenants, scenario)


def test_an_identity_provider_that_is_down_is_told_after_a_few(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        supplier = await acme.supplier()
        for name in "abcd":
            await acme.invite(supplier, f"{name}@supplier.example")
        acme.accounts.down = True
        with pytest.raises(IdentityProviderUnavailable):
            await acme.work()
        tried = "SELECT id FROM suppliers.people WHERE tried_at IS NOT NULL"
        assert await acme.sql.admin(tried) == "SELECT 3"

    with_companies(migrated, connect, tenants, scenario)


def test_an_account_that_nobody_wrote_down_goes_too(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        here, there = await acme.supplier(), await globex.supplier()
        access = (await acme.invite(here, BIA)).json()["id"]
        await acme.accounts.create_account(BIA, "en")  # and the worker died
        assert (await acme.ask("POST", f"/suppliers/{here}/people/{access}:end")).status_code == 204
        await acme.work()
        assert acme.accounts.by_email == {}
        # One that another customer has let in stays.
        access = (await acme.invite(here, RUI)).json()["id"]
        _, person = await globex.joined(there, RUI)
        assert (await acme.ask("POST", f"/suppliers/{here}/people/{access}:end")).status_code == 204
        await acme.work()
        assert acme.accounts.by_email == {RUI: UUID(person)}

    with_companies(migrated, connect, tenants, scenario)


def test_an_account_that_is_being_deleted_lets_nobody_in(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        _, person = await acme.joined(await acme.supplier(), BIA)
        there = await globex.supplier()
        acme.accounts.locked.add(BIA)
        await globex.invite(there, BIA)
        await globex.work()
        assert await globex.people(there) == {BIA: "inviting"}
        await acme.accounts.delete_account(UUID(person))
        await globex.rest()
        await globex.work()
        assert await globex.people(there) == {BIA: "invited"}
        assert str(acme.accounts.by_email[BIA]) != person

    with_companies(migrated, connect, tenants, scenario)


def test_the_databases_clock_decides_the_step(
    migrated: str, connect: Connect, tenants: list[TenantContext], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An access that is over ends, with its event, and gets no mail, also from a worker whose clock is behind."""

    async def scenario(acme: Company, _: Company) -> None:
        supplier = await acme.supplier()
        access, _account = await acme.joined(supplier, BIA)
        past = "UPDATE suppliers.people SET ends_at = clock_timestamp() - interval '1 minute' WHERE id = $1"
        await acme.sql.admin(past, UUID(access))
        mails = len(acme.accounts.mailed)
        with monkeypatch.context() as behind:
            behind.setattr(Person, "over", lambda *_: False)
            assert await acme.work() is False
        assert len(acme.accounts.mailed) == mails and acme.accounts.by_email == {}
        assert (await acme.log(access))[-1] == "supplier_person.ended"
        # And one that a new invitation ends.
        access, _account = await acme.joined(supplier, RUI)
        await acme.sql.admin(past, UUID(access))
        assert (await acme.invite(supplier, RUI)).status_code == 202
        assert (await acme.log(access))[-1] == "supplier_person.ended"

    with_companies(migrated, connect, tenants, scenario)


async def go_on() -> None: ...


@pytest.mark.parametrize("same", [False, True])
def test_an_erasure_waits_for_a_worker_that_has_the_address(
    migrated: str, connect: Connect, tenants: list[TenantContext], same: bool
) -> None:
    """Of another tenant, whose account it then leaves, or of its own, without a deadlock."""

    async def scenario(acme: Company, globex: Company) -> None:
        accounts, find = acme.accounts, acme.accounts.find_account
        inviting = acme if same else globex
        if not same:
            await acme.joined(await acme.supplier(), BIA)
        there = await inviting.supplier()
        await inviting.invite(there, BIA)
        reached, let_go = asyncio.Event(), asyncio.Event()

        async def slow(email: str) -> tenancy.Account | None:
            found = await find(email)
            reached.set()
            await let_go.wait()
            return found

        accounts.find_account = slow  # type: ignore[method-assign]
        working = asyncio.create_task(inviting.work())
        await reached.wait()
        async with work_as(OFFBOARD) as work:
            erasing = asyncio.create_task(SupplierAccountStore(work, acme.context, accounts).erase(go_on))
            await asyncio.sleep(1)
            assert not erasing.done()
            let_go.set()
            await asyncio.gather(working, erasing)
        assert set(accounts.by_email) == (set() if same else {BIA})
        assert await inviting.people(there) == ({None: "ended"} if same else {BIA: "invited"})

    with_companies(migrated, connect, tenants, scenario)


def test_an_invitation_that_no_worker_saw_does_not_stop_an_erasure(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        supplier = await acme.supplier()
        await acme.invite(supplier, BIA)
        async with work_as(OFFBOARD) as work:
            store = SupplierAccountStore(work, acme.context, None)  # an environment without the realm
            assert await store.refusals() == [] and await store.erase(go_on) == 1
            assert await store.held() == {"people": 0}
        assert await acme.people(supplier) == {None: "ended"}

    with_companies(migrated, connect, tenants, scenario)


def test_a_customer_who_invites_during_a_deletion_is_part_of_it(
    migrated: str, connect: Connect, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        _, person = await acme.joined(await acme.supplier(), BIA)
        there = await globex.supplier()

        async def invited_meanwhile(_: float) -> None:
            await globex.invite(there, BIA)
            await globex.work()

        async with work_as(SUBJECT) as work:
            done = await tenancy.delete_user(
                work,
                user_id=UUID(person),
                email=BIA,
                reference="DSR-1",
                leave_without_admin=False,
                actor=Actor.operator("test"),
                directory=Realm(acme.accounts, acme.context.tenant_id, globex.context.tenant_id),
                contexts=operator_context,
                pause=invited_meanwhile,
                of_suppliers=True,
            )
        assert len(done.tenants) == 2 and acme.accounts.by_email == {}
        assert await globex.people(there) == {None: "ended"}

    with_companies(migrated, connect, tenants, scenario)
