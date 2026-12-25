"""The language on a user's profile (issue #240): signed tokens through the real app, on a migrated throwaway database.

Run `make up` first, then `pytest -m integration`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

import asyncpg
import httpx
import pytest
from test_ingestion import new_tenant
from test_me import AUDIENCE, ISSUER, _keys, signed_in

from horizon.core.db_roles import API
from horizon.core.http.access_tokens import AccessTokenVerifier
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.entrypoints.api import create_app

pytestmark = pytest.mark.integration

Connect = Callable[[str, str], Awaitable[asyncpg.Connection]]


def with_api(scenario: Callable[[httpx.AsyncClient], Awaitable[None]]) -> None:
    async def run() -> None:
        app = create_app(load_settings())
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.MockTransport(_keys)) as provider,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http,
        ):
            app.state.token_verifier = AccessTokenVerifier(issuer=ISSUER, audience=AUDIENCE, http=provider)
            await scenario(http)

    asyncio.run(run())


async def stored(http: httpx.AsyncClient, caller: dict[str, str]) -> str | None:
    answer = await http.get("/v1/me", headers=caller)
    assert answer.status_code == 200, answer.text
    locale: str | None = answer.json()["locale"]
    return locale


def test_a_user_reads_back_the_locale_they_saved(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario(http: httpx.AsyncClient) -> None:
        ana = signed_in(await new_tenant(tenants, "acme"), "user-ana", "Ana")  # no role is needed
        assert await stored(http, ana) is None
        for locale in ("en", "es-419", "pt-BR"):
            saved = await http.put("/v1/me/locale", json={"locale": locale}, headers=ana)
            assert (saved.status_code, saved.json()) == (200, {"locale": locale})
            assert await stored(http, ana) == locale
        assert (await http.put("/v1/me/locale", json={"locale": "fr"}, headers=ana)).status_code == 422
        assert await stored(http, ana) == "pt-BR"

    with_api(scenario)


def test_a_user_changes_only_their_own_locale(migrated: str, connect: Connect, tenants: list[TenantContext]) -> None:
    async def scenario(http: httpx.AsyncClient) -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        ana = signed_in(acme, "user-ana", "Ana", "tenant-admin")
        others = [
            signed_in(acme, "user-bruno", "Bruno", "viewer"),
            signed_in(globex, "user-ana", "Ana", "viewer"),
            signed_in(globex, "user-carla", "Carla", "viewer"),
        ]
        for other in others[:2]:
            await http.put("/v1/me/locale", json={"locale": "es-419"}, headers=other)

        spoofed = await http.put(  # nothing but the token chooses the tenant or the user
            "/v1/me/locale",
            params={"tenant_id": str(globex.tenant_id), "user_id": "user-carla"},
            json={"locale": "en"},
            headers={**ana, "X-Tenant-Id": str(globex.tenant_id)},
        )
        named = await http.put("/v1/me/locale", json={"locale": "en", "user_id": "user-carla"}, headers=ana)

        assert (spoofed.status_code, named.status_code) == (200, 422)
        assert await stored(http, ana) == "en"
        assert [await stored(http, other) for other in others] == ["es-419", "es-419", None]

        api = await connect(API, migrated)  # RLS itself: bound to globex, the API's role finds no row of acme's
        try:
            async with api.transaction():
                await api.execute("SELECT set_config('app.tenant_id', $1, true)", str(globex.tenant_id))
                changed = await api.execute("UPDATE identity.user_preferences SET locale = 'pt-BR'")
                assert changed == "UPDATE 1"  # user-ana at globex
        finally:
            await api.close()
        assert (await stored(http, ana), await stored(http, others[0])) == ("en", "es-419")

    with_api(scenario)
