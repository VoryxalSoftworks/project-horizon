"""Answering a user who asks for their data (issue #465, ADR-0027) in the local Keycloak, as the provisioner's client
with the permissions the realm gives it: what it reads, corrects and deletes. The tenants' tables and the stops
half-way are in test_data_subjects.py. Every realm user here is made by the test. Run `make up` first."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest

from horizon.core.db_roles import ADMIN
from horizon.core.settings import load_settings
from horizon.entrypoints import admin as commands
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application.data_subjects import delete_user

pytestmark = pytest.mark.integration
Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]


def _support() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "core/http/keycloak_support.py"
    spec = importlib.util.spec_from_file_location("keycloak_support_for_data_subjects", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their module up
    spec.loader.exec_module(module)
    return module


support = _support()


@pytest.fixture(scope="module")
def admin(local_keycloak: None) -> Iterator[Any]:
    keycloak = support.Admin()
    yield keycloak
    keycloak.close()


def ask(call: str, *arguments: object) -> Any:  # noqa: ANN401 - each call has its own answer
    """One call of the adapter, as the operator commands make it."""

    async def run() -> object:
        async with httpx.AsyncClient(timeout=10) as http:
            directory = tenancy.KeycloakOrganizations.from_settings(load_settings(), http)
            return await getattr(directory, call)(*arguments)

    return asyncio.run(run())


def test_the_commands_answer_a_user_from_the_terminal(
    migrated: str,
    connect: Connect,
    admin: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The three commands as an operator runs them, on a real database and a real Keycloak; only the wait is cut."""
    tenant = uuid4()
    user = admin.user(admin.organization(tenant))
    new = f"new-{uuid4().hex[:8]}@example.test"
    who = ["--user", user.id, "--reference", "DSR-1"]
    output, changes, address = tmp_path / "export.json", tmp_path / "changes.json", tmp_path / "email.txt"

    assert commands.main(["user-export", *who, "--output", str(output)]) == 0
    exported = json.loads(output.read_text(encoding="utf-8"))
    assert exported["account"]["data"]["email"] == user.email
    assert [each["tenant_id"] for each in exported["tenants"]] == [str(tenant)]

    changes.write_text(json.dumps({"email": new}), encoding="utf-8")
    assert commands.main(["user-correct", *who, "--changes", str(changes)]) == 0
    assert admin.get(f"/users/{user.id}")["username"] == new

    waited: list[float] = []

    async def pause(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setitem(delete_user.__kwdefaults__, "pause", pause)
    address.write_text(user.email, encoding="utf-8")
    assert commands.main(["user-delete", *who, "--email-file", str(address)]) == 1  # the old address is not theirs now
    assert admin.get(f"/users/{user.id}")["enabled"] and waited == []
    address.write_text(new, encoding="utf-8")
    assert commands.main(["user-delete", *who, "--email-file", str(address)]) == 0
    assert admin.get(f"/users/{user.id}") is None and waited == [330]

    async def recorded() -> list[str]:
        root = await connect(ADMIN, migrated)
        try:
            query = "SELECT action FROM audit.events WHERE tenant_id = $1 AND target_id = $2 ORDER BY occurred_at"
            return [row["action"] for row in await root.fetch(query, tenant, user.id)]
        finally:
            await root.close()

    actions = ["user.data_exported", "user.corrected", "user.data_deleted", "user.account_deleted"]
    assert asyncio.run(recorded()) == actions
    printed = capsys.readouterr()
    assert user.email not in printed.out + printed.err and new not in printed.out + printed.err


def test_an_export_has_the_account_and_no_secret(admin: Any) -> None:  # noqa: ANN401
    user = admin.user(admin.organization(uuid4()), roles=("viewer",))
    with support.Browser() as browser:
        browser.sign_in(user)
        data = ask("account_data", UUID(user.id))
    assert (data["email"], data["firstName"], data["roles"]) == (user.email, "Synthetic", ["viewer"])
    assert sorted(each["type"] for each in data["credentials"]) == ["otp", "password"]
    (session,) = data["sessions"]
    assert session["ipAddress"]
    content = json.dumps(data)
    assert user.otp_secret not in content and "secretData" not in content and "credentialData" not in content
    with pytest.raises(tenancy.UserNotFound):
        ask("account_data", uuid4())


@pytest.mark.parametrize("username", [None, "plain"])
def test_a_corrected_address_replaces_the_old_one_everywhere_and_is_unverified(
    admin: Any,  # noqa: ANN401
    username: str | None,
) -> None:
    """Also for an account whose user name was not its address."""
    name = f"plain-{uuid4().hex[:8]}" if username else None
    user = admin.user(admin.organization(uuid4()), username=name)
    new = f"new-{uuid4().hex[:8]}@example.test"
    before = admin.get(f"/users/{user.id}")

    ask("correct_account", UUID(user.id), tenancy.correction_of({"email": new, "last_name": "Corrected"}))

    after = admin.get(f"/users/{user.id}")
    assert (after["email"], after["username"], after["emailVerified"]) == (new, new, False)
    assert (after["firstName"], after["lastName"]) == ("Synthetic", "Corrected")
    assert after["enabled"] and after.get("attributes") == before.get("attributes")
    assert user.email not in json.dumps(after)
    assert admin.credential_types(user) == ["otp", "password"]  # the second factor stays

    ask("correct_account", UUID(user.id), tenancy.correction_of({"first_name": "Again"}))
    assert admin.get(f"/users/{user.id}")["email"] == new


def test_an_address_of_another_account_is_refused(admin: Any) -> None:  # noqa: ANN401
    user, other = admin.user(), admin.user()
    with pytest.raises(tenancy.AddressTaken):
        ask("correct_account", UUID(user.id), tenancy.correction_of({"email": other.email}))
    assert admin.get(f"/users/{user.id}")["email"] == user.email


def test_a_deleted_account_is_gone_with_its_membership_and_nobody_elses(admin: Any) -> None:  # noqa: ANN401
    organization = admin.organization(uuid4())
    user, other = admin.user(organization), admin.user(organization)
    ask("delete_account", UUID(user.id))
    ask("delete_account", UUID(user.id))  # again: no error
    assert admin.get(f"/users/{user.id}") is None
    assert [each["id"] for each in admin.get(f"/organizations/{organization}/members")] == [other.id]
    assert support.browser_login(user).tokens is None


def test_every_tenant_is_found_the_closed_ones_too(admin: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ANN401
    from horizon.modules.tenancy.infrastructure import keycloak_organizations

    monkeypatch.setattr(keycloak_organizations, "_PAGE", 2)  # several pages
    tenants = [uuid4() for _ in range(5)]
    made = [admin.organization(tenant) for tenant in tenants]
    asyncio.run(_disable(made[0]))
    found = {each.tenant_id: each.enabled for each in ask("tenant_organizations")}
    assert {tenant: found.get(tenant) for tenant in tenants} == {tenant: tenant != tenants[0] for tenant in tenants}


async def _disable(organization_id: str) -> None:
    async with httpx.AsyncClient(timeout=10) as http:
        directory = tenancy.KeycloakOrganizations.from_settings(load_settings(), http)
        await directory.enable_organization(organization_id, enabled=False)
