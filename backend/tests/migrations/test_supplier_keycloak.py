"""A supplier's person from the invitation to the end, with the local Keycloak, its mail and the portal's own service
(issue #145, ADR-0036). Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
import importlib.util
import secrets
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from uuid import UUID

import httpx
import jwt
import pytest
from supplier_attacks import SEND, Connect
from supplier_support import Company, with_companies

from horizon.core.db_roles import API, SUBJECT, SUPPLIER, WORKER
from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.http.errors import Unauthenticated
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints import admin as commands
from horizon.modules.tenancy import api as tenancy
from horizon_portal.app import create_app

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("local_lake", "local_keycloak")]

PASSWORD = "Synthetic-" + secrets.token_urlsafe(12)
WEB = "horizon-portal-web"


def _support() -> ModuleType:
    """`keycloak_support` for the suppliers' realm."""
    path = Path(__file__).resolve().parents[1] / "core/http/keycloak_support.py"
    spec = importlib.util.spec_from_file_location("keycloak_support_for_suppliers", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look their module up
    spec.loader.exec_module(module)
    of: Any = module
    of.REALM = "horizon-suppliers"
    of.ISSUER = f"{of.KEYCLOAK}/realms/{of.REALM}"
    of.REDIRECT = "http://localhost:5175/callback"
    return module


support: Any = _support()


@pytest.fixture
def realm() -> Iterator[Any]:
    keycloak = support.Admin()
    yield keycloak
    keycloak.close()


@pytest.fixture
def mailbox() -> Iterator[Any]:
    box = support.Mailbox()
    yield box
    box.close()


def set_up(realm: Any, link: str, email: str) -> dict[str, str]:  # noqa: ANN401
    """Follow the mailed link, set a password, and sign in with a new second factor: the tokens."""
    with support.Browser() as browser:
        browser.follow_access_link(link, new_password=PASSWORD)
    user = support.User(realm.get("/users", email=email, exact="true")[0]["id"], email, PASSWORD, None, None, email)
    without = support.browser_login(user, client_id=WEB)
    assert without.tokens is None and support.asks_to_set_up_otp(without.page)  # a password alone is not enough
    login = support.browser_login(user, client_id=WEB, set_up_otp=True)
    assert login.tokens is not None, login.page
    return dict(login.tokens)


def refresh(tokens: dict[str, str]) -> int:
    form = {"grant_type": "refresh_token", "client_id": WEB, "refresh_token": tokens["refresh_token"]}
    return httpx.post(f"{support.ISSUER}/protocol/openid-connect/token", data=form, timeout=10).status_code


def test_a_suppliers_person_from_the_invitation_to_the_end(
    migrated: str, connect: Connect, tenants: list[TenantContext], realm: Any, mailbox: Any
) -> None:
    async def scenario(acme: Company, _: Company) -> None:
        async with httpx.AsyncClient(timeout=10) as http:
            accounts = tenancy.KeycloakOrganizations.for_suppliers(load_settings(), http)
            acme.accounts = cast(Any, accounts)
            supplier, email = await acme.supplier(), f"s-{secrets.token_hex(6)}@supplier.example"
            access = (await acme.invite(supplier, email, "es-419")).json()["id"]
            assert await acme.work() is False
            [account] = await asyncio.to_thread(realm.get, "/users", email=email, exact="true")
            realm.track(f"/users/{account['id']}")
            mail = await asyncio.to_thread(mailbox.link_to, email)
            text = (await asyncio.to_thread(mailbox.newest, email))["Text"]
            assert "Acme" not in text and "Synthetic supplier" not in text  # the mail names no customer
            tokens = await asyncio.to_thread(set_up, realm, mail, email)

            claims = jwt.decode(tokens["access_token"], options={"verify_signature": False})
            assert (claims["sub"], claims["azp"]) == (account["id"], WEB)
            assert "horizon-portal" in str(claims["aud"]) and "horizon-api" not in str(claims["aud"])
            settings = load_settings()
            assert settings.oidc_issuer is not None
            customers = AccessTokenVerifier(issuer=settings.oidc_issuer, audience="horizon-api", http=http)
            with pytest.raises(Unauthenticated):
                await customers.verify(f"Bearer {tokens['access_token']}")

            app = create_app(load_settings(local_database_role=SUPPLIER))
            headers = {"Authorization": f"Bearer {tokens['access_token']}"}
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://portal/portal/v1", headers=headers
                ) as me,
            ):
                assert (await me.get("http://portal/readyz")).json()["status"] == "ready"
                await read(acme, me, supplier)
                # What the person is told about themself, with the client's own rights.
                found = await commands._export_user(
                    load_settings(local_database_role=SUBJECT), UUID(account["id"]), "DSR-1", commands.SUPPLIERS
                )
                assert found.document["account"]["data"]["email"] == email  # type: ignore[index]
                assert [each["tenant_id"] for each in found.document["tenants"]] == []  # type: ignore[attr-defined]

                ended = await acme.ask("POST", f"/suppliers/{supplier}/people/{access}:end")
                assert ended.status_code == 204
                assert (await me.get("/customers")).json() == {"customers": []}  # the token is as good as before
                await acme.work()
            assert await asyncio.to_thread(realm.get, f"/users/{account['id']}") is None
            assert await asyncio.to_thread(refresh, tokens) == 400

    with_companies(migrated, connect, tenants, scenario)


async def read(acme: Company, me: httpx.AsyncClient, supplier: str) -> None:
    """The person accepts, and reads what was sent."""
    tenant = acme.context.tenant_id
    [customer] = (await me.get("/customers")).json()["customers"]
    assert (customer["tenant_id"], customer["customer"], customer["accepted"]) == (str(tenant), "Acme", False)
    here = f"/customers/{tenant}"
    assert (await me.get(f"{here}/forecasts")).json() == {"forecasts": []}
    assert [(await me.post(f"{here}:accept")).status_code for _ in range(2)] == [204, 204]
    elsewhere = await me.post(f"/customers/{UUID(int=7)}:accept")
    assert (elsewhere.status_code, elsewhere.json()["code"]) == (404, "supplier_access_not_found")

    share = await acme.sql.share(tenant, UUID(supplier))
    copy = await acme.sql.prepare(tenant, UUID(supplier), share, "ITEM-1")
    more = (
        "INSERT INTO suppliers.copy_lines (tenant_id, copy_id, place, item_code, quantities) "
        "SELECT $1, $2, n, 'ITEM-' || n, '{1,2.5}' FROM generate_series(2, 450) AS n"
    )
    await acme.sql.run(WORKER, tenant, more, tenant, copy)
    path = f"{here}/forecasts/{copy}"
    assert (await me.get(path)).json()["code"] == "supplier_copy_not_found"  # nobody sent it yet
    ready = (
        "UPDATE suppliers.copies SET status = 'ready', starts = '{2027-01-04,2027-01-11,2027-01-18}', lines = 450, "
        "missing = '{GONE}', missing_locations = '{}' WHERE id = $1"
    )
    await acme.sql.run(WORKER, tenant, ready, copy)
    await acme.sql.run(API, tenant, SEND, copy)
    [listed] = (await me.get(f"{here}/forecasts")).json()["forecasts"]
    assert listed == (await me.get(path)).json()
    assert (listed["periods"], listed["until"]) == (["2027-01-04", "2027-01-11"], "2027-01-18")
    assert "GONE" not in str(listed) and "a-planner" not in str(listed)
    places, cursor, pages = [], None, 0
    while pages == 0 or cursor:
        page = (await me.get(f"{path}/lines", params={"cursor": cursor} if cursor else {})).json()
        places += [line["place"] for line in page["items"]]
        cursor, pages = page["next_cursor"], pages + 1
    assert (places, pages) == (list(range(1, 451)), 3)
    assert (await me.get(f"{path}/lines", params={"cursor": "x"})).json()["code"] == "invalid_cursor"
    assert (await me.get(f"{path}/lines", params={"limit": 201})).status_code == 422
    assert await acme.log(str(copy)) == ["supplier_copy.opened"]
