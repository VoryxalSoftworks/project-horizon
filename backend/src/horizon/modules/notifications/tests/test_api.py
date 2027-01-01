"""The routes without a database: who may call them, and what they refuse."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.types import ASGIApp, Receive, Scope, Send

from horizon.core.http.identity import RequestIdentity
from horizon.core.http.problems import install_problem_handlers
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.notifications.api import router
from horizon.modules.notifications.application import notices
from horizon.modules.notifications.domain.notices import ALWAYS_TOLD, Channels, NoticeKind

TENANT = TenantContext(uuid.UUID("7c0d1f5e-0000-4000-8000-000000000115"))
PREFERENCES = "/v1/me/notification-preferences"


class SignedIn:
    """Every request comes from this caller, as if their token had been verified."""

    def __init__(self, app: ASGIApp, identity: RequestIdentity) -> None:
        self.app = app
        self.identity = identity

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            scope.setdefault("state", {})["identity"] = self.identity
        await self.app(scope, receive, send)


def client(identity: RequestIdentity) -> TestClient:
    app = FastAPI()
    install_problem_handlers(app)
    app.state.rate_limiter = None
    app.include_router(router)
    app.state.unit_of_work = object.__new__(UnitOfWork)  # never used: a stand-in, or refused before
    app.add_middleware(SignedIn, identity=identity)
    return TestClient(app)


def choice(kind: str = "run_failed", *, in_app: Any = True, mail: Any = False) -> dict[str, Any]:  # noqa: ANN401
    return {"kind": kind, "in_app": in_app, "mail": mail}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/notifications"),
        ("GET", "/v1/notifications/unread-count"),
        ("POST", f"/v1/notifications/{TENANT.tenant_id}:read"),
        ("POST", "/v1/notifications:read-all"),
        ("GET", PREFERENCES),
        ("PUT", PREFERENCES),
    ],
)
def test_an_api_key_has_no_notifications(method: str, path: str) -> None:
    key = RequestIdentity(TENANT, "a-key", key_permissions=frozenset())
    body = {"preferences": [choice()]} if method == "PUT" else None
    answer = client(key).request(method, path, json=body)

    assert (answer.status_code, answer.json()["code"]) == (403, "forbidden")


@pytest.mark.parametrize(
    "chosen",
    [[], [choice(), choice()], [choice("mention")], [choice(mail="sometimes")], [{"kind": "run_failed", "mail": True}]],
)
def test_preferences_name_each_kind_once_and_say_yes_or_no(chosen: list[dict[str, Any]]) -> None:
    answer = client(RequestIdentity(TENANT, "ana")).put(PREFERENCES, json={"preferences": chosen})

    assert answer.status_code == 422


def test_preferences_answer_every_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    async def set_channels(
        _work: object, context: TenantContext, user_id: str, chosen: dict[NoticeKind, Channels]
    ) -> dict[NoticeKind, Channels]:
        assert (context, user_id) == (TENANT, "ana")  # from the token, never the request
        return {kind: chosen.get(kind, Channels()) for kind in NoticeKind if kind not in ALWAYS_TOLD}

    monkeypatch.setattr(notices, "set_channels", set_channels)
    answer = client(RequestIdentity(TENANT, "ana")).put(PREFERENCES, json={"preferences": [choice()]})

    assert answer.json() == {
        "preferences": [
            choice("run_completed", in_app=True, mail=True),
            choice("run_failed", in_app=True, mail=False),
            choice("comment_mention", in_app=True, mail=True),
            choice("comment_reply", in_app=True, mail=True),
            choice("sso_ending", in_app=True, mail=True),
            choice("deadline_soon", in_app=True, mail=True),
            choice("deadline_passed", in_app=True, mail=True),
            choice("urgent_purchases", in_app=True, mail=True),
            choice("scim_key_ending", in_app=True, mail=True),
            choice("schedule_missed", in_app=True, mail=True),
        ]  # and none of support access: nobody can switch those off
    }


@pytest.mark.parametrize("kind", sorted(ALWAYS_TOLD))
def test_a_notice_of_support_access_has_no_preference(kind: NoticeKind) -> None:
    off = choice(kind.value, in_app=False, mail=False)
    answer = client(RequestIdentity(TENANT, "ana")).put(PREFERENCES, json={"preferences": [off]})

    assert answer.status_code == 422
