"""Changing a member's roles in the local Keycloak (issue #12), as the operator command does with the members
client: the next token carries the new roles, the old sessions end, and the change is in the tenant's audit log and
in no other's. Run `make up` first."""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import jwt
import pytest
from sqlalchemy import text
from test_access_revocation import ACTOR, admin, events, new_tenant, operator, refresh, support

from horizon.core.database import create_database_engine
from horizon.core.operator import operator_context
from horizon.core.settings import load_settings
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy

__all__ = ["admin"]  # the fixture
pytestmark = pytest.mark.integration


def change(tenant_id: UUID, user_id: str, *roles: str) -> bool:
    async def run() -> bool:
        async with operator(changes_roles=True) as (work, directory):
            return await tenancy.set_member_roles(
                work,
                operator_context(tenant_id),
                user_id=UUID(user_id),
                roles=frozenset(roles),
                actor=ACTOR,
                directory=directory,
            )

    return asyncio.run(run())


def signed_in_roles(user: Any) -> tuple[set[str], dict[str, str]]:  # noqa: ANN401 - keycloak_support.User
    tokens = support.browser_login(user).tokens
    assert tokens is not None
    claims = jwt.decode(tokens["access_token"], options={"verify_signature": False})
    return set(claims.get("resource_access", {}).get("horizon-api", {}).get("roles", [])), tokens


def role_events(tenant_id: UUID, user_id: str) -> list[audit.Event]:
    return [each for each in events(tenant_id) if each.target_id == user_id]


def test_a_role_change_reaches_the_next_token_and_the_audit_log(
    migrated: str,
    admin: Any,  # noqa: ANN401, F811
) -> None:
    (tenant, organization_id), (other, _) = new_tenant(admin), new_tenant(admin)
    user = admin.user(organization_id, roles=("viewer", "contributor"))
    held, tokens = signed_in_roles(user)
    assert held == {"viewer", "contributor"}

    assert change(tenant.id, user.id, "viewer", "approver") is True

    assert refresh(tokens).status_code == 400  # the sessions ended
    assert signed_in_roles(user)[0] == {"viewer", "approver"}
    (event,) = role_events(tenant.id, user.id)
    assert (event.action, event.actor_type, event.target_type) == (
        "member.roles_changed",
        audit.ActorType.OPERATOR,
        "user",
    )
    assert event.details == {"roles_before": "contributor,viewer", "roles_after": "approver,viewer"}
    assert role_events(other.id, user.id) == []

    assert change(tenant.id, user.id, "approver", "viewer") is False  # the same roles: recorded all the same
    assert len(role_events(tenant.id, user.id)) == 2


def test_the_last_tenant_admin_keeps_the_role(migrated: str, admin: Any) -> None:  # noqa: ANN401, F811
    tenant, organization_id = new_tenant(admin)
    last = admin.user(organization_id, roles=("tenant-admin", "viewer"))
    other = admin.user(organization_id, roles=("viewer",))
    _, tokens = signed_in_roles(last)

    with pytest.raises(tenancy.LastTenantAdmin):
        change(tenant.id, last.id, "viewer")
    assert refresh(tokens).status_code == 200  # the sessions go on
    assert signed_in_roles(last)[0] == {"tenant-admin", "viewer"}
    assert role_events(tenant.id, last.id) == []

    change(tenant.id, last.id, "tenant-admin", "approver")  # they stay an admin
    change(tenant.id, other.id, "tenant-admin")
    assert change(tenant.id, last.id, "viewer") is True


def test_a_member_without_roles_can_be_given_some(migrated: str, admin: Any) -> None:  # noqa: ANN401, F811
    tenant, organization_id = new_tenant(admin)
    user = admin.user(organization_id, roles=())
    assert change(tenant.id, user.id, "demand-planner") is True
    assert signed_in_roles(user)[0] == {"demand-planner"}


def test_users_of_other_tenants_are_not_changed(migrated: str, admin: Any) -> None:  # noqa: ANN401, F811
    (acme, acme_organization), (globex, globex_organization) = new_tenant(admin), new_tenant(admin)
    theirs = admin.user(globex_organization)
    shared = admin.user(acme_organization, globex_organization)

    with pytest.raises(tenancy.MemberNotFound):
        change(acme.id, theirs.id, "tenant-admin")
    with pytest.raises(tenancy.RolesShared):
        change(acme.id, shared.id, "tenant-admin")

    assert signed_in_roles(theirs)[0] == {"viewer"}
    for tenant in (acme, globex):
        assert role_events(tenant.id, theirs.id) == role_events(tenant.id, shared.id) == []


def test_a_change_that_fails_is_undone_and_leaves_no_event(
    migrated: str,
    admin: Any,  # noqa: ANN401, F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant, organization_id = new_tenant(admin)
    user = admin.user(organization_id, roles=("viewer", "contributor"))

    async def down(self: object, user_id: UUID) -> None:
        raise tenancy.IdentityProviderUnavailable("the identity provider failed")

    monkeypatch.setattr(tenancy.KeycloakOrganizations, "end_sessions", down)  # after the roles changed
    with pytest.raises(tenancy.IdentityProviderUnavailable):
        change(tenant.id, user.id, "approver")

    assert signed_in_roles(user)[0] == {"viewer", "contributor"}
    assert role_events(tenant.id, user.id) == []


async def until_a_change_waits_for_the_lock() -> None:
    engine = create_database_engine(load_settings())
    waiting = text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
    try:
        async with asyncio.timeout(15):
            while True:
                async with engine.connect() as connection:
                    if (await connection.execute(waiting)).scalar_one():
                        return
                await asyncio.sleep(0.05)
    finally:
        await engine.dispose()


def test_two_changes_at_once_run_one_after_the_other(
    migrated: str, admin: Any, monkeypatch: pytest.MonkeyPatch
) -> None:  # noqa: ANN401, F811
    """The first change fails after its grant, while the second waits for the lock: the second starts from the
    roles put back, and stands."""
    tenant, organization_id = new_tenant(admin)
    user = admin.user(organization_id, roles=("viewer",))
    end_sessions = tenancy.KeycloakOrganizations.end_sessions

    waited = False

    async def both() -> list[bool | BaseException]:
        nonlocal waited
        reached, first = asyncio.Event(), True

        async def fail_first(self: tenancy.KeycloakOrganizations, user_id: UUID) -> None:
            nonlocal first, waited
            if first:
                first = False
                reached.set()
                await until_a_change_waits_for_the_lock()
                waited = True
                raise tenancy.IdentityProviderUnavailable("the identity provider failed")
            await end_sessions(self, user_id)

        monkeypatch.setattr(tenancy.KeycloakOrganizations, "end_sessions", fail_first)

        async def set_roles(role: str) -> bool:
            async with operator(changes_roles=True) as (work, directory):
                return await tenancy.set_member_roles(
                    work,
                    operator_context(tenant.id),
                    user_id=UUID(user.id),
                    roles=frozenset({role}),
                    actor=ACTOR,
                    directory=directory,
                )

        async def second() -> bool:
            await reached.wait()
            return await set_roles("approver")

        return await asyncio.gather(set_roles("planning-admin"), second(), return_exceptions=True)

    failed, stood = asyncio.run(both())
    assert waited  # both really ran at once
    assert isinstance(failed, tenancy.IdentityProviderUnavailable) and stood is True
    assert signed_in_roles(user)[0] == {"approver"}
    (event,) = role_events(tenant.id, user.id)
    assert event.details == {"roles_before": "viewer", "roles_after": "approver"}
