"""A test app with the conventions installed, and a stand-in for the auth layer (#11): the identity comes from
test headers. Never in the real app, which has no way to set an identity until #11."""

from __future__ import annotations

import uuid

from fastapi import FastAPI
from starlette.types import ASGIApp, Receive, Scope, Send

from horizon.core.http.identity import RequestIdentity
from horizon.core.http.problems import install_problem_handlers
from horizon.core.http.rate_limits import RateLimitHeadersMiddleware
from horizon.core.logging import RequestContextMiddleware
from horizon.core.tenancy import TenantContext

TENANT_HEADER = "x-test-tenant"
USER_HEADER = "x-test-user"


class FakeAuth:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = dict(scope["headers"])
            tenant = headers.get(TENANT_HEADER.encode())
            if tenant is not None:
                user = headers.get(USER_HEADER.encode(), b"user-1").decode()
                identity = RequestIdentity(TenantContext(uuid.UUID(tenant.decode())), user)
                scope.setdefault("state", {})["identity"] = identity
        await self.app(scope, receive, send)


def conventions_app() -> FastAPI:
    app = FastAPI()
    app.state.rate_limiter = None
    install_problem_handlers(app)
    app.add_middleware(FakeAuth)
    app.add_middleware(RateLimitHeadersMiddleware)
    app.add_middleware(RequestContextMiddleware)
    return app


def as_caller(tenant: uuid.UUID, user: str = "user-1") -> dict[str, str]:
    return {TENANT_HEADER: str(tenant), USER_HEADER: user}
