"""What tenant admins see of their company's directory (issue #592): its keys, when it last called, how many people it
provisions and who still has access, on the real API and a migrated throwaway database.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import time
from typing import Any

import pytest
from scim_support import Company, with_companies
from sqlalchemy import text
from test_ingestion import runtime
from test_me import signed_in

from horizon.core.db_roles import ADMIN, API
from horizon.core.permissions import MATRIX, TENANT_ADMIN
from horizon.core.tenancy import TenantContext

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

KEYS, PEOPLE, KEPT = "/v1/provisioning/keys", "/v1/provisioning/people", "/v1/provisioning/people/with-access"


async def read(company: Company, path: str, **params: str | int) -> dict[str, Any]:
    headers = signed_in(company.context, "user-admin", "Admin", TENANT_ADMIN)
    answer = await company.http.get(path, headers=headers, params=params)
    assert answer.status_code == 200, answer.text
    found: dict[str, Any] = answer.json()
    return found


async def kept(company: Company) -> dict[str | None, tuple[str, bool]]:
    """Who still has access: by address, the reason and whether they were deleted."""
    return {each["email"]: (each["reason"], each["deleted"]) for each in (await read(company, KEPT))["items"]}


async def write(tenant: TenantContext, sql: str, **values: object) -> None:
    async with runtime(ADMIN) as (owner, _), owner.transaction(tenant) as connection:
        await connection.execute(text(sql), {"tenant": tenant.tenant_id, **values})


def test_counts_and_who_still_has_access(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        assert await read(acme, PEOPLE) == {"provisioned": 0, "active": 0, "inactive": 0, "with_access": 0}
        ana, admin = await acme.add("ana", displayName="Ana S."), await acme.add("admin")
        await acme.add("bia")
        acme.member("ana")
        await acme.set_active(ana, False)
        [waiting] = (await read(acme, KEPT))["items"]
        assert (waiting["email"], waiting["name"], waiting["reason"]) == (acme.address("ana"), "Ana S.", "waiting")
        await acme.set_active(admin, False)
        await acme.work()
        assert await kept(acme) == {acme.address("admin"): ("last_tenant_admin", False)}
        assert await read(acme, PEOPLE) == {"provisioned": 3, "active": 1, "inactive": 2, "with_access": 1}

    with_companies(tenants, scenario)


def test_somebody_deleted_is_listed_with_the_members_address(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        admin = await acme.add("admin")
        await acme.next_day()  # the members are listed
        assert (await acme.call("DELETE", f"/Users/{admin['id']}")).status_code == 204
        await acme.work()
        assert (await acme.rows())[0]["address"] is None
        assert await kept(acme) == {acme.address("admin"): ("last_tenant_admin", True)}
        assert await read(acme, PEOPLE) == {"provisioned": 0, "active": 0, "inactive": 0, "with_access": 1}

    with_companies(tenants, scenario)


def test_who_is_let_back_in_or_shut_out_leaves_the_list(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        admin = await acme.add("admin")
        await acme.set_active(admin, False)
        await acme.work()
        assert len(await kept(acme)) == 1
        await acme.set_active(admin, True)
        assert await kept(acme) == {}
        await acme.set_active(admin, False)
        await acme.work()
        acme.member("second", federated=False, roles={"tenant-admin"})
        await acme.next_day()  # there is another admin now
        assert await kept(acme) == {}
        assert (await read(acme, PEOPLE))["inactive"] == 1

    with_companies(tenants, scenario)


def test_who_lost_access_in_another_way_leaves_the_list_within_a_day(
    migrated: str, tenants: list[TenantContext]
) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        people = [await acme.add(name) for name in ("admin", "both")]
        both = acme.member("both")
        both.organizations.add(f"kc-{globex.context.tenant_id}")
        for person in people:
            await acme.set_active(person, False)
        await acme.work()
        assert await kept(acme) == {
            acme.address("admin"): ("last_tenant_admin", False),
            acme.address("both"): ("managed_member", False),
        }
        both.enabled = False  # an operator's `deactivate-user`
        await acme.next_day()
        assert await kept(acme) == {acme.address("admin"): ("last_tenant_admin", False)}

    with_companies(tenants, scenario)


def test_pages_of_ten_thousand(migrated: str, tenants: list[TenantContext]) -> None:
    """The most a tenant can have, all of them waiting, and as many deleted ones whose rows stay."""

    async def scenario(acme: Company, _: Company) -> None:
        for deleted in (False, True):
            await write(
                acme.context,
                "INSERT INTO tenancy.scim_users (tenant_id, id, user_name, address, active, due, deleted_at) "
                "SELECT :tenant, gen_random_uuid(), CASE WHEN NOT :deleted THEN a END, CASE WHEN NOT :deleted THEN a "
                "END, false, NOT :deleted, CASE WHEN :deleted THEN now() END "
                "FROM (SELECT 'p' || n || '@example.test' AS a FROM generate_series(1, 10000) n) people",
                deleted=deleted,
            )
        async with runtime(ADMIN) as (owner, _), owner.engine.connect() as connection:
            await connection.execute(text("ANALYZE tenancy.scim_users"))
            await connection.commit()
        took: dict[str, float] = {}
        for path in (PEOPLE, KEPT):
            each = []
            for _i in range(10):
                start = time.perf_counter()
                await read(acme, path)
                each.append(1000 * (time.perf_counter() - start))
            took[path] = sorted(each)[5]
        print("median ms of a request, 10,000 waiting and 10,000 deleted:", took)  # noqa: T201 - the measurement
        assert (await read(acme, PEOPLE))["with_access"] == 10_000

        seen: list[str] = []
        page = await read(acme, KEPT, limit=1000)
        while True:
            seen += [one["id"] for one in page["items"]]
            if page["next_cursor"] is None:
                break
            page = await read(acme, KEPT, limit=1000, cursor=page["next_cursor"])
        assert (len(seen), len(set(seen)), seen == sorted(seen)) == (10_000, 10_000, True)

        async with runtime(API) as (api, _), api.transaction(acme.context) as connection:
            plan = await connection.execute(
                text(
                    "EXPLAIN SELECT id FROM tenancy.scim_users WHERE NOT active AND (due OR refused IS NOT NULL) "
                    "ORDER BY id LIMIT 51"
                )
            )
            assert "scim_users_with_access" in "\n".join(plan.scalars())

    with_companies(tenants, scenario)


def test_the_keys_that_work_and_the_last_one_that_ended(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        admin = signed_in(acme.context, "user-admin", "Admin", TENANT_ADMIN)
        assert (await acme.make_key("data.read")).status_code == 201  # not the directory's
        first = await read(acme, KEYS)
        assert (len(first["keys"]), first["last_ended"], first["last_called_at"]) == (1, None, None)
        assert first["keys"][0]["ends_soon"] is False
        await acme.call("GET", "/Users")
        called = await read(acme, KEYS)
        assert called["last_called_at"] == called["keys"][0]["last_used_at"] is not None

        new = (await acme.make_key()).json()
        both = await read(acme, KEYS)
        assert [each["id"] for each in both["keys"]] == [new["id"], first["keys"][0]["id"]]
        assert both["keys"][0]["last_used_at"] is None  # not set at the provider yet
        for each in both["keys"]:
            assert (await acme.http.delete(f"/v1/api-keys/{each['id']}", headers=admin)).status_code == 204
        ended = await read(acme, KEYS)
        assert (ended["keys"], ended["last_ended"]["id"]) == ([], first["keys"][0]["id"])
        assert ended["last_called_at"] == called["last_called_at"]  # outlives the key
        assert "secret" not in str(ended) and "hzk_" not in str(ended)

    with_companies(tenants, scenario)


def test_another_tenants_people_and_keys_are_not_seen(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, globex: Company) -> None:
        ana = await acme.add("ana")
        await acme.set_active(ana, False)
        assert await kept(globex) == {}
        assert (await read(globex, PEOPLE))["provisioned"] == 0
        keys = await read(globex, KEYS)
        assert (len(keys["keys"]), keys["last_called_at"]) == (1, None)
        assert keys["keys"][0]["id"] != (await read(acme, KEYS))["keys"][0]["id"]

    with_companies(tenants, scenario)


def test_only_a_tenant_admin_reads_it(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        others = signed_in(acme.context, "user-ana", "Ana", *(role for role in MATRIX if role != TENANT_ADMIN))
        for path in (KEYS, PEOPLE, KEPT):
            for headers in (others, {"Authorization": f"Bearer {acme.key}"}):
                assert (await acme.http.get(path, headers=headers)).status_code == 403

    with_companies(tenants, scenario)
