import uuid

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient
from starlette.middleware.base import RequestResponseEndpoint

from horizon.core.errors import HorizonError
from horizon.core.http.identity import RequestIdentity
from horizon.core.http.problems import install_problem_handlers
from horizon.core.permissions import ROLES, Permission
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.billing import api
from horizon.modules.billing.domain.errors import BillingError

TENANT = TenantContext(uuid.UUID("7c0d1f5e-0000-4000-8000-000000000572"))


def test_module_exposes_its_public_interface() -> None:
    assert "record_daily_usage" in api.__all__
    assert "check_limit" in api.__all__


def test_module_errors_are_horizon_errors() -> None:
    assert issubclass(BillingError, HorizonError)
    assert BillingError.code == "billing_error"


@pytest.mark.parametrize("path", ["/v1/invoices", f"/v1/invoices/{TENANT.tenant_id}"])
@pytest.mark.parametrize(
    "caller",
    [
        RequestIdentity(TENANT, "user-1", frozenset(ROLES) - {"tenant-admin"}),
        RequestIdentity(TENANT, "a-key", key_permissions=frozenset(Permission) - {Permission.BILLING_MANAGE}),
    ],
    ids=["every other role", "an API key"],
)
def test_invoices_need_billing_manage(path: str, caller: RequestIdentity) -> None:
    app = FastAPI()
    install_problem_handlers(app)
    app.state.rate_limiter = None
    app.state.unit_of_work = object.__new__(UnitOfWork)  # never used: refused before
    app.include_router(api.router)

    @app.middleware("http")
    async def signed_in(request: Request, call_next: RequestResponseEndpoint) -> Response:
        request.state.identity = caller
        return await call_next(request)

    answer = TestClient(app).get(path)
    assert (answer.status_code, answer.json()["code"]) == (403, "forbidden")
