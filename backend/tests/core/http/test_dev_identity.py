"""The development identity (issue #102): one fixed caller for the local web app until Keycloak (M0.4). It works
only when `HORIZON_ENVIRONMENT=local`; every other environment refuses to start with it."""

from __future__ import annotations

import asyncio
import uuid

import httpx
import pytest
from fastapi import FastAPI

from horizon.core.http.conventions import api_router
from horizon.core.http.dev_identity import DEV_USER, dev_identity
from horizon.core.http.identity import Identity
from horizon.core.http.problems import install_problem_handlers
from horizon.core.settings import SettingsError, load_settings
from horizon.entrypoints.api import create_app

TENANT = uuid.UUID("7c0d1f5e-0000-4000-8000-000000000102")


def test_the_dev_identity_is_off_unless_a_tenant_is_set() -> None:
    assert dev_identity(load_settings()) is None


def test_the_dev_identity_works_only_in_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_DEV_TENANT", str(TENANT))
    monkeypatch.setenv("HORIZON_DEV_ROLES", "planning-admin,viewer")

    identity = dev_identity(load_settings())

    assert identity is not None
    assert (identity.tenant.tenant_id, identity.user_id) == (TENANT, DEV_USER)
    assert identity.roles == frozenset({"planning-admin", "viewer"})


@pytest.mark.parametrize("environment", ["ci", "preview", "sandbox", "dev", "staging", "production"])
def test_settings_refuse_it_in_any_other_environment(monkeypatch: pytest.MonkeyPatch, environment: str) -> None:
    monkeypatch.setenv("HORIZON_ENVIRONMENT", environment)
    monkeypatch.setenv("HORIZON_DEV_TENANT", str(TENANT))

    with pytest.raises(SettingsError, match="HORIZON_DEV_TENANT"):
        load_settings()


def test_an_unknown_role_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_DEV_TENANT", str(TENANT))
    monkeypatch.setenv("HORIZON_DEV_ROLES", "root")

    with pytest.raises(SettingsError, match="HORIZON_DEV_ROLES"):
        load_settings()


def test_the_app_refuses_to_start_with_it_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_DEV_TENANT", str(TENANT))
    # Past the settings validator, and without the Keycloak secrets that the api does not start with either.
    without_secrets = {
        "ch_provisioner_password": None,
        "keycloak_provisioner_secret": None,
        "keycloak_members_secret": None,
        "keycloak_supplier_accounts_secret": None,
    }
    forged = load_settings().model_copy(update={"environment": "staging", **without_secrets})

    with pytest.raises(SettingsError, match="HORIZON_DEV_TENANT"):
        create_app(forged)


def _app(with_dev_identity: bool, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setenv("HORIZON_DEV_TENANT", str(TENANT))
    app = FastAPI()
    app.state.rate_limiter = None
    app.state.token_verifier = None
    app.state.dev_identity = dev_identity(load_settings()) if with_dev_identity else None
    install_problem_handlers(app)
    router = api_router()

    @router.get("/who")
    async def who(identity: Identity) -> dict[str, str]:
        return {"tenant": str(identity.tenant.tenant_id), "user": identity.user_id}

    app.include_router(router)
    return app


def _get(app: FastAPI, headers: dict[str, str] | None = None) -> httpx.Response:
    async def main() -> httpx.Response:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as http:
            return await http.get("/v1/who", headers=headers)

    return asyncio.run(main())


def test_a_request_without_a_token_acts_as_the_dev_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = _get(_app(True, monkeypatch))

    assert answer.status_code == 200
    assert answer.json() == {"tenant": str(TENANT), "user": DEV_USER}


def test_a_request_with_a_token_never_falls_back_to_it(monkeypatch: pytest.MonkeyPatch) -> None:
    answer = _get(_app(True, monkeypatch), {"authorization": "Bearer forged"})

    assert answer.status_code == 401


def test_without_it_a_request_without_a_token_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _get(_app(False, monkeypatch)).status_code == 401
