"""The console's own contract, `api/console.openapi.yaml`, from which its web app's client is generated (issue #548)."""

from __future__ import annotations

from pathlib import Path

import yaml
from fastapi.testclient import TestClient

from horizon.core.db_roles import CONSOLE
from horizon.core.http.contract import contract_violations
from horizon.core.settings import load_settings
from horizon.modules.billing import api as billing
from horizon_console import openapi
from horizon_console.app import create_app
from horizon_console.identity import PLATFORM_ADMIN, PlatformTokenVerifier, PlatformUser
from horizon_console.routes import PREFIX

API = Path(__file__).resolve().parents[3] / "api"
STALE = "api/console.openapi.yaml is out of date: run `uv run --project backend python -m horizon_console.openapi`"


class _Everyone(PlatformTokenVerifier):
    def __init__(self) -> None: ...

    async def verify(self, authorization: str | None) -> PlatformUser:
        return PlatformUser("synthetic", frozenset({PLATFORM_ADMIN}))


def test_the_committed_contract_matches_the_console() -> None:
    assert openapi.contract_path() == API / "console.openapi.yaml"
    assert openapi.contract_path().read_bytes() == openapi.render().encode(), STALE


def test_every_route_declares_what_it_answers() -> None:
    app = create_app(load_settings(local_database_role=CONSOLE))
    paths = app.openapi()["paths"]

    assert contract_violations(app, prefix=PREFIX) == []
    # Those of support access are in test_support_routes.py.
    named = {path.removeprefix(PREFIX) for path in paths if path.startswith(PREFIX) and "/support-accesses" not in path}
    assert named == {
        "/plans",
        "/tenants",
        "/tenants/{tenant_id}",
        "/tenants/{tenant_id}/plan",
        "/tenants/{tenant_id}/feature-flags",
        "/tenants/{tenant_id}/feature-flags/{key}",
        "/tenant-requests",
        "/tenant-requests/{request_id}",
    }


def test_the_customers_contract_does_not_name_the_console() -> None:
    contract = yaml.safe_load((API / "openapi.yaml").read_text(encoding="utf-8"))

    assert not [path for path in contract["paths"] if "console" in path]


def test_the_console_says_what_each_plan_gives() -> None:
    app = create_app(load_settings(local_database_role=CONSOLE))
    app.state.token_verifier = _Everyone()  # no lifespan: neither a database nor a realm
    answer = TestClient(app).get(f"{PREFIX}/plans").json()["plans"]

    assert [one["plan"] for one in answer] == ["essencial", "profissional", "enterprise"]
    for one in answer:
        limits = billing.PLANS[one["plan"]].limits
        assert one["active_series_limit"] == limits[billing.Meter.ACTIVE_SERIES]
        assert one["planner_seats_limit"] == limits[billing.Meter.PLANNER_SEATS]
