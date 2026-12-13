"""Changing a member's roles (08 §3), on a migrated throwaway database: every change is recorded as
`member.roles_changed` in the audit log (08 §10), in the tenant that made it, and nowhere else.

The identity provider is stood in for by an in-memory directory; the Keycloak adapter itself is covered by
tests/core/http/test_keycloak_directory.py. Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from test_audit import events_of
from test_ingestion import ACTOR, new_tenant, runtime
from test_upload_routes import HeaderIdentity

from horizon.core.db_roles import API
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints.api import create_app
from horizon.modules.identity import api as identity

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake")]

ADMIN = ("tenant-admin",)
CHANGED = "member.roles_changed"


class Directory:
    """An identity provider in memory: each user's organizations (as tenant ids) and roles."""

    def __init__(self) -> None:
        self.organizations: dict[uuid.UUID, list[str | None]] = {}
        self.roles: dict[uuid.UUID, set[str]] = {}
        # That call raises once: "grant" and "revoke" before changing anything, "grant_applied" after the grant
        # took effect (an answer lost on the way back)
        self.fail_on: str | None = None

    def member(self, *tenants: TenantContext, roles: tuple[str, ...] = ("viewer",)) -> uuid.UUID:
        user = uuid.uuid4()
        self.organizations[user] = [str(tenant.tenant_id) for tenant in tenants]
        self.roles[user] = set(roles)
        return user

    async def organizations_of(self, user_id: uuid.UUID) -> list[str | None] | None:
        return self.organizations.get(user_id)

    async def roles_of(self, user_id: uuid.UUID) -> frozenset[str]:
        return frozenset(self.roles.get(user_id, ()))

    async def grant(self, user_id: uuid.UUID, roles: frozenset[str]) -> None:
        if self.fail_on == "grant":
            raise ConnectionError("the identity provider went away")
        self.roles[user_id] |= roles
        if self.fail_on == "grant_applied":
            self.fail_on = None
            raise ConnectionError("the identity provider went away")

    async def revoke(self, user_id: uuid.UUID, roles: frozenset[str]) -> None:
        if self.fail_on == "down":
            raise ConnectionError("the identity provider is down")
        if self.fail_on == "revoke":
            self.fail_on = None  # the restore that follows works
            raise ConnectionError("the identity provider went away")
        self.roles[user_id] -= roles


def change(directory: Directory, context: TenantContext, user: uuid.UUID, *roles: str) -> frozenset[str]:
    async def scenario() -> frozenset[str]:
        async with runtime(API) as (work, _):
            return await identity.change_roles(work, directory, context, user, frozenset(roles), actor=ACTOR)

    return asyncio.run(scenario())


def changes(context: TenantContext) -> list[dict[str, Any]]:
    events = asyncio.run(events_of(context))
    return [
        {"target": event.target_id, "actor": event.actor_id, **event.details}
        for event in events
        if event.action == CHANGED
    ]


def test_a_role_change_records_the_old_and_new_roles(migrated: str, tenants: list[TenantContext]) -> None:
    acme = asyncio.run(new_tenant(tenants, "acme"))
    directory = Directory()
    user = directory.member(acme, roles=("viewer", "contributor"))

    assert change(directory, acme, user, "viewer", "approver") == {"viewer", "approver"}
    assert directory.roles[user] == {"viewer", "approver"}
    assert changes(acme) == [
        {"target": str(user), "actor": ACTOR.id, "roles_before": "contributor,viewer", "roles_after": "approver,viewer"}
    ]


def test_the_same_roles_again_change_and_record_nothing(migrated: str, tenants: list[TenantContext]) -> None:
    acme = asyncio.run(new_tenant(tenants, "acme"))
    directory = Directory()
    user = directory.member(acme, roles=("viewer",))

    assert change(directory, acme, user, "viewer") == {"viewer"}
    assert changes(acme) == []


def test_a_user_of_another_tenant_is_not_found(migrated: str, tenants: list[TenantContext]) -> None:
    acme = asyncio.run(new_tenant(tenants, "acme"))
    globex = asyncio.run(new_tenant(tenants, "globex"))
    directory = Directory()
    theirs = directory.member(globex, roles=("viewer",))

    for user in (theirs, uuid.uuid4()):
        with pytest.raises(identity.MemberNotFound):
            change(directory, acme, user, "tenant-admin")
    assert directory.roles[theirs] == {"viewer"}
    assert changes(acme) == changes(globex) == []


def test_a_user_of_several_organizations_is_refused(migrated: str, tenants: list[TenantContext]) -> None:
    acme = asyncio.run(new_tenant(tenants, "acme"))
    globex = asyncio.run(new_tenant(tenants, "globex"))
    directory = Directory()
    shared = directory.member(acme, globex, roles=("viewer",))

    with pytest.raises(identity.RolesShared):
        change(directory, acme, shared, "tenant-admin")
    assert directory.roles[shared] == {"viewer"}
    assert changes(acme) == changes(globex) == []


@pytest.mark.parametrize("failing", ["grant", "grant_applied", "revoke"])
def test_a_change_that_fails_is_undone_and_leaves_no_event(
    migrated: str, tenants: list[TenantContext], failing: str
) -> None:
    acme = asyncio.run(new_tenant(tenants, "acme"))
    directory = Directory()
    user = directory.member(acme, roles=("viewer", "contributor"))
    directory.fail_on = failing

    with pytest.raises(ConnectionError):
        change(directory, acme, user, "viewer", "approver")  # grants approver, then revokes contributor
    assert directory.roles[user] == {"viewer", "contributor"}
    assert changes(acme) == []


def test_a_change_that_cannot_be_undone_keeps_its_error_and_says_so(
    migrated: str, tenants: list[TenantContext], caplog: pytest.LogCaptureFixture
) -> None:
    acme = asyncio.run(new_tenant(tenants, "acme"))
    directory = Directory()
    user = directory.member(acme, roles=("viewer", "contributor"))
    directory.fail_on = "down"  # revoking fails, during the change and while undoing it

    with caplog.at_level(logging.ERROR, logger="horizon.identity"), pytest.raises(ConnectionError, match="is down"):
        change(directory, acme, user, "viewer", "approver")
    assert changes(acme) == []
    [logged] = [entry for entry in caplog.records if entry.name == "horizon.identity"]
    assert logged.user_id == str(user) and "approver" not in logged.getMessage()  # ids, never role names


def with_api(directory: Directory | None, scenario: Callable[[httpx.AsyncClient], Awaitable[Any]]) -> Any:  # noqa: ANN401
    """The real app and its lifespan, with the in-memory directory in place of Keycloak's (None: no admin client)."""

    async def run() -> Any:  # noqa: ANN401
        app = create_app(load_settings())
        app.add_middleware(HeaderIdentity)
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            app.state.role_directory = directory
            return await scenario(http)

    return asyncio.run(run())


def caller(context: TenantContext, roles: tuple[str, ...]) -> dict[str, str]:
    return {"x-test-tenant": str(context.tenant_id), "x-test-roles": ",".join(roles)}


def test_a_tenant_admin_changes_roles_over_http(migrated: str, tenants: list[TenantContext]) -> None:
    acme = asyncio.run(new_tenant(tenants, "acme"))
    globex = asyncio.run(new_tenant(tenants, "globex"))
    directory = Directory()
    user = directory.member(acme, roles=("viewer",))
    theirs = directory.member(globex, roles=("viewer",))

    async def scenario(http: httpx.AsyncClient) -> list[tuple[int, Any]]:
        answers = []
        for path, body, roles in [
            (f"/v1/members/{user}/roles", {"roles": ["approver", "viewer"]}, ("planning-admin", "viewer")),
            (f"/v1/members/{user}/roles", {"roles": ["superuser"]}, ADMIN),
            (f"/v1/members/{theirs}/roles", {"roles": ["tenant-admin"]}, ADMIN),
            (f"/v1/members/{user}/roles", {"roles": ["approver", "viewer", "approver"]}, ADMIN),
        ]:
            response = await http.put(path, json=body, headers=caller(acme, roles))
            answers.append((response.status_code, response.json().get("code", response.json())))
        return answers

    assert with_api(directory, scenario) == [
        (403, "forbidden"),
        (422, "validation_failed"),
        (404, "member_not_found"),
        (200, {"user_id": str(user), "roles": ["approver", "viewer"]}),
    ]
    assert directory.roles == {user: {"approver", "viewer"}, theirs: {"viewer"}}
    assert [(event["target"], event["actor"]) for event in changes(acme)] == [(str(user), "user-1")]
    assert changes(globex) == []


def test_without_an_admin_client_role_changes_are_unavailable(migrated: str, tenants: list[TenantContext]) -> None:
    acme = asyncio.run(new_tenant(tenants, "acme"))

    async def scenario(http: httpx.AsyncClient) -> tuple[int, str]:
        response = await http.put(f"/v1/members/{uuid.uuid4()}/roles", json={"roles": []}, headers=caller(acme, ADMIN))
        return response.status_code, response.json()["code"]

    assert with_api(None, scenario) == (503, "identity_unavailable")
