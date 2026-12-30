"""A tenant's directory calling SCIM, and the identity worker making what it asks for, for the SCIM tests (issue #134).
The identity provider is in memory; the real Keycloak is in test_scim_access.py."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
from members_support import InMemoryDirectory, User
from sqlalchemy import text
from test_ingestion import new_tenant, runtime
from test_me import signed_in
from test_user_locale import with_api

from horizon.core.db_roles import API, IDENTITY
from horizon.core.http.pagination import PageParams
from horizon.core.http.scim import PREFIX, SCIM_JSON
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.tenancy import api as tenancy
from horizon.modules.tenancy.application.scim_access import apply_changes, look_again
from horizon.modules.tenancy.application.scim_group_access import apply_group_changes, tidy_groups
from horizon.modules.tenancy.domain.scim_filter import GROUP
from horizon.modules.tenancy.domain.sso import GroupRole, Provider, ProviderSettings
from horizon.modules.tenancy.infrastructure import sso_table

SYSTEM = audit.Actor.system("t-synthetic:scim-apply:people")
CORE = "urn:ietf:params:scim:schemas:core:2.0:User"
PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


async def prove(api: UnitOfWork, context: TenantContext, *names: str, state: str = "proven") -> None:
    """Make these the tenant's domains, as the DNS check does."""
    async with api.transaction(context) as connection:
        for name in names:
            await connection.execute(
                text(
                    "INSERT INTO tenancy.sso_domains (tenant_id, id, name, token, state) "
                    "VALUES (:tenant, :id, :name, :token, :state)"
                ),
                {"tenant": context.tenant_id, "id": uuid4(), "name": name, "token": "0" * 32, "state": state},
            )


@dataclass
class Company:
    """A tenant, the key its directory has, and its people in Keycloak."""

    http: httpx.AsyncClient
    context: TenantContext
    keycloak: InMemoryDirectory
    domain: str
    key: str = field(default="", repr=False)

    async def make_key(self, *permissions: str, roles: tuple[str, ...] = ("tenant-admin",)) -> httpx.Response:
        body = {"name": "directory", "permissions": permissions or ("scim.provision",)}
        return await self.http.post(
            "/v1/api-keys", json=body, headers=signed_in(self.context, "user-admin", "Admin", *roles)
        )

    async def call(self, method: str, path: str, body: object = None, **params: str) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self.key}", "Accept": SCIM_JSON}
        content = None if body is None else httpx.Request("POST", "http://x", json=body).content
        if body is not None:
            headers["Content-Type"] = SCIM_JSON
        return await self.http.request(method, f"{PREFIX}{path}", content=content, headers=headers, params=params)

    def address(self, name: str) -> str:
        return f"{name}@{self.domain}"

    async def add(self, who: str, /, **attributes: object) -> dict[str, Any]:
        body = {"schemas": [CORE], "userName": self.address(who), **attributes}
        answer = await self.call("POST", "/Users", body)
        assert answer.status_code == 201, answer.text
        found: dict[str, Any] = answer.json()
        return found

    async def patch(self, user: dict[str, Any], *operations: dict[str, Any]) -> httpx.Response:
        return await self.call("PATCH", f"/Users/{user['id']}", {"schemas": [PATCH], "Operations": list(operations)})

    async def add_group(self, name: str, *members: dict[str, Any], **attributes: object) -> dict[str, Any]:
        body = {"schemas": [GROUP], "displayName": name, "members": named(*members), **attributes}
        answer = await self.call("POST", "/Groups", body)
        assert answer.status_code == 201, answer.text
        found: dict[str, Any] = answer.json()
        return found

    async def patch_group(self, group: dict[str, Any], *operations: dict[str, Any]) -> httpx.Response:
        return await self.call("PATCH", f"/Groups/{group['id']}", {"schemas": [PATCH], "Operations": list(operations)})

    async def join(self, group: dict[str, Any], *members: dict[str, Any]) -> None:
        answer = await self.patch_group(group, {"op": "Add", "path": "members", "value": named(*members)})
        assert answer.status_code == 204, answer.text

    async def leave(self, group: dict[str, Any], *members: dict[str, Any]) -> None:
        answer = await self.patch_group(group, {"op": "Remove", "path": "members", "value": named(*members)})
        assert answer.status_code == 204, answer.text

    async def members_of(self, group: dict[str, Any]) -> set[str]:
        answer = await self.call("GET", f"/Groups/{group['id']}")
        assert answer.status_code == 200, answer.text
        return {each["value"] for each in answer.json()["members"]}

    async def pair(self, *pairs: tuple[str, str], status: str = "done") -> None:
        """Ask for these pairs of group and role, as the settings of the connection do, and say how it ended. Nothing is
        made in Keycloak."""
        async with runtime(API) as (api, _), api.transaction(self.context) as connection:
            now = await sso_table.get_connection(connection)
            version = 1 if now is None else now.version + 1
            settings = ProviderSettings(Provider.OKTA, client_id="synthetic", host="synthetic.okta.com")
            assert await sso_table.put_connection(
                connection,
                self.context.tenant_id,
                settings,
                [GroupRole(*pair) for pair in pairs],
                enabled=True,
                secret_ends_on=None,
                secret=None,
                sign_out=False,
                version=version,
            )
        if status != "running":
            async with runtime(IDENTITY) as (work, _), work.transaction(self.context) as connection:
                error = None if status == "done" else "change_not_made"
                await sso_table.finish_connection(connection, version, error_code=error)

    async def to_look_at(self) -> list[dict[str, Any]]:
        async with runtime(API) as (api, _), api.transaction(self.context) as connection:
            found = await connection.execute(text("SELECT * FROM tenancy.scim_group_changes ORDER BY user_id"))
            return [dict(row) for row in found.mappings()]

    async def set_active(self, user: dict[str, Any], active: bool) -> dict[str, Any]:  # noqa: FBT001
        answer = await self.patch(user, {"op": "replace", "value": {"active": active}})
        assert answer.status_code == 200, answer.text
        found: dict[str, Any] = answer.json()
        return found

    async def reads_active(self, user: dict[str, Any]) -> bool:
        return bool((await self.call("GET", f"/Users/{user['id']}")).json()["active"])

    def member(self, name: str, *, federated: bool = True, **values: object) -> User:
        """Somebody of the company who has an account: through its provider, or with a Horizon password."""
        alias = {f"t-{self.context.tenant_id}"} if federated else set()
        return self.keycloak.user(
            self.address(name),
            self.context.tenant_id,
            **{"federated": federated, "providers": alias, "password": not federated, "roles": {"viewer"}, **values},
        )

    # ---- the identity worker --------------------------------------------------------------------------------- #

    async def work(self) -> None:
        """What the workflow does, to its end."""
        async with runtime(IDENTITY) as (work, _):
            while await apply_changes(work, self.context, actor=SYSTEM, directory=self.keycloak):
                pass
            while await apply_group_changes(work, self.context, actor=SYSTEM, directory=self.keycloak):
                pass

    async def next_day(self) -> int:
        async with runtime(IDENTITY) as (work, _):
            await tenancy.sync_members(work, self.context, actor=SYSTEM, directory=self.keycloak)
            found = await look_again(work, self.context, actor=SYSTEM, directory=self.keycloak)
            await tidy_groups(work, self.context)
            return found

    async def listed(self, user: User) -> tuple[str, set[str]] | None:
        """The member's state and roles in the tenant's list."""
        async with runtime(API) as (api, _), api.transaction(self.context) as connection:
            query = text("SELECT state, roles FROM tenancy.members WHERE user_id = :user")
            row = (await connection.execute(query, {"user": str(user.id)})).one_or_none()
        return None if row is None else (row.state, set(row.roles))

    async def rows(self) -> list[dict[str, Any]]:
        async with runtime(API) as (api, _), api.transaction(self.context) as connection:
            found = await connection.execute(text("SELECT * FROM tenancy.scim_users ORDER BY id"))
            return [dict(row) for row in found.mappings()]

    async def is_due(self) -> bool:
        async with runtime(API) as (api, _), api.transaction(self.context) as connection:
            query = text("SELECT count(*) FROM core.due_work WHERE tenant_id = :tenant AND kind = 'scim-apply'")
            return bool((await connection.execute(query, {"tenant": self.context.tenant_id})).scalar_one())

    async def events(self, *kinds: str, user: UUID | None = None) -> list[audit.Event]:
        """The log's events of these kinds, the first one first."""
        async with runtime(API) as (api, _):
            found, _ = await audit.list_events(api, self.context, audit.EventFilter(), PageParams(500, None))
        kinds = kinds or ("scim.", "member.")
        wanted = [each for each in found if each.action.startswith(kinds) and each.action != "member.list_corrected"]
        return [each for each in reversed(wanted) if user is None or each.target_id == str(user)]


def named(*members: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"value": each["id"]} for each in members]


def with_companies(tenants: list[TenantContext], scenario: Callable[[Company, Company], Awaitable[None]]) -> None:
    """Two tenants with a proven domain and a key each, and a tenant admin who has a Horizon account."""

    async def run(http: httpx.AsyncClient) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        keycloak = InMemoryDirectory(acme.tenant_id, globex.tenant_id)
        companies = [
            Company(http, each, keycloak, f"{each.tenant_id.hex[-12:]}.example.test") for each in (acme, globex)
        ]
        async with runtime(API) as (api, _):
            for each in companies:
                await prove(api, each.context, each.domain)
        for each in companies:
            each.member("admin", federated=False, roles={"tenant-admin"})
            made = await each.make_key()
            assert made.status_code == 201, made.text
            each.key = made.json()["key"]
        await scenario(*companies)

    with_api(run)
