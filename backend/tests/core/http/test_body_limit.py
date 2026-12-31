"""The limit on request bodies (horizon.core.http.body_limit): refused before anything reads them."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

from fastapi.testclient import TestClient
from http_support import as_caller, conventions_app
from pydantic import BaseModel

from horizon.core.http.body_limit import MAX_BODY, BodyLimitMiddleware
from horizon.core.http.conventions import api_router
from horizon.core.http.scim import MAX_GROUP_BODY, body_limit_of
from horizon.core.settings import load_settings
from horizon.entrypoints.api import create_app

LIMIT = 1000


class Thing(BaseModel):
    text: str


def client(seen: list[str]) -> TestClient:
    app = conventions_app()
    app.add_middleware(BodyLimitMiddleware, max_body=LIMIT)
    router = api_router()

    @router.put("/things")
    async def put_thing(thing: Thing) -> dict[str, int]:
        seen.append(thing.text)
        return {"length": len(thing.text)}

    app.include_router(router)
    return TestClient(app)


def body(size: int) -> bytes:
    return b'{"text":"' + b"x" * (size - 11) + b'"}'


def chunks(content: bytes) -> Iterator[bytes]:
    """A body with no declared length (chunked transfer)."""
    for start in range(0, len(content), 100):
        yield content[start : start + 100]


def test_a_body_within_the_limit_is_served() -> None:
    seen: list[str] = []
    headers = {**as_caller(uuid.uuid4()), "content-type": "application/json"}
    for content in (body(LIMIT), chunks(body(LIMIT))):
        response = client(seen).put("/v1/things", content=content, headers=headers)
        assert response.status_code == 200, response.text
    assert len(seen) == 2


def test_a_declared_body_over_the_limit_is_refused_without_reading_it() -> None:
    seen: list[str] = []
    response = client(seen).put("/v1/things", content=body(LIMIT + 1), headers={"content-type": "application/json"})
    assert response.status_code == 413 and response.json()["code"] == "request_too_large"
    assert response.headers["content-type"] == "application/problem+json"
    assert seen == []


def test_a_streamed_body_is_refused_as_soon_as_it_passes_the_limit() -> None:
    """Without a token too: the body is read before the caller's identity, so the limit must come first."""
    seen: list[str] = []
    sent = 0

    def endless() -> Iterator[bytes]:
        nonlocal sent
        yield b'{"text":"'
        for _ in range(10_000):
            sent += 100
            yield b"x" * 100

    response = client(seen).put("/v1/things", content=endless(), headers={"content-type": "application/json"})
    assert response.status_code == 413 and response.json()["code"] == "request_too_large"
    assert seen == []


def test_the_api_limits_bodies_before_it_checks_the_caller() -> None:
    app = create_app(load_settings(), readiness_checks={})
    with TestClient(app) as api:
        big = api.post(
            "/v1/uploads", content=chunks(body(MAX_BODY + 100)), headers={"content-type": "application/json"}
        )
        small = api.post("/v1/uploads", json={})
    assert (big.status_code, big.json()["code"]) == (413, "request_too_large")
    assert small.status_code in (401, 422)  # within the limit: the route answers


def test_only_the_groups_of_scim_take_a_larger_body() -> None:
    for path in ("/v1/scim/v2/Groups", "/v1/scim/v2/Groups/some-id"):
        assert body_limit_of(path, MAX_BODY) == MAX_GROUP_BODY
    for path in ("/v1/scim/v2/Users", "/v1/scim/v2/GroupsOfMine", "/v1/uploads", "/Groups"):
        assert body_limit_of(path, MAX_BODY) == MAX_BODY
