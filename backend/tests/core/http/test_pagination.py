"""Cursor pagination (09-api-design §3.1): keyset pages that walk a list exactly once, and cursors that cannot
be reused for another query."""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from http_support import conventions_app
from sqlalchemy import Integer, String, column, select, values

from horizon.core.database import create_database_engine
from horizon.core.http.errors import InvalidCursor
from horizon.core.http.pagination import (
    CursorPage,
    PageParams,
    decode_cursor,
    encode_cursor,
    page_params,
    paginate,
    query_digest,
)
from horizon.core.settings import load_settings

QUERY = query_digest("/v1/things", "filter=", "order=id")


@pytest.mark.parametrize(
    "key",
    [
        [1, "a"],
        [uuid.uuid4()],
        [datetime(2027, 3, 1, 12, tzinfo=UTC), date(2027, 3, 1)],
        [Decimal("12.50"), -3],
    ],
)
def test_a_cursor_round_trips_its_key(key: list[object]) -> None:
    assert decode_cursor(encode_cursor(QUERY, key), QUERY, [type(v) for v in key]) == key  # type: ignore[arg-type]


def test_a_cursor_belongs_to_its_query() -> None:
    cursor = encode_cursor(QUERY, [1])
    with pytest.raises(InvalidCursor):
        decode_cursor(cursor, query_digest("/v1/things", "filter=status in ('x')", "order=id"), [int])


@pytest.mark.parametrize(
    "cursor",
    [
        "not base64 !",
        base64.urlsafe_b64encode(b"[1, 2]").decode(),
        base64.urlsafe_b64encode(json.dumps({"v": 2, "q": QUERY, "k": [["i", "1"]]}).encode()).decode(),
        base64.urlsafe_b64encode(json.dumps({"v": 1, "q": QUERY, "k": [["x", "1"]]}).encode()).decode(),
        base64.urlsafe_b64encode(json.dumps({"v": 1, "q": QUERY, "k": [["i", "1"], ["i", "2"]]}).encode()).decode(),
        base64.urlsafe_b64encode(json.dumps({"v": 1, "q": QUERY, "k": [["u", "not-a-uuid"]]}).encode()).decode(),
        *(
            base64.urlsafe_b64encode(json.dumps({"v": 1, "q": QUERY, "k": [entry]}).encode()).decode()
            for entry in (
                ["n", "abc"],  # decimal.InvalidOperation
                ["n", "NaN"],
                ["n", "1e999999999"],  # a decimal where the column holds an int: the tag is checked
                ["u", 123],  # not a string
                ["s", "x"],  # a string where the column holds an int
                ["i", "9" * 5000],  # an int too long to be a key
                ["t", "2027-01-01T00:00:00"],  # no timezone
                "flat",
                ["i"],
            )
        ),
        "a" * 1025,
    ],
)
def test_a_tampered_cursor_is_invalid(cursor: str) -> None:
    with pytest.raises(InvalidCursor):
        decode_cursor(cursor, QUERY, [int])


@pytest.mark.parametrize("bad", [True, None, 1.5, datetime(2027, 1, 1)])
def test_a_key_value_has_one_reading(bad: object) -> None:
    with pytest.raises(TypeError):
        encode_cursor(QUERY, [bad])  # type: ignore[list-item]


def test_limit_and_cursor_are_bounded() -> None:
    app = conventions_app()

    @app.get("/things")
    async def things(page: PageParams = Depends(page_params)) -> CursorPage[int]:  # noqa: B008
        return CursorPage[int](items=[page.limit], next_cursor=None)

    client = TestClient(app)
    assert client.get("/things").json() == {"items": [100], "next_cursor": None}
    assert client.get("/things?limit=1000").status_code == 200
    for query in ("limit=0", "limit=1001", "cursor=" + "a" * 1025):
        response = client.get(f"/things?{query}")
        assert (response.status_code, response.json()["code"]) == (422, "validation_failed")


@pytest.mark.integration
@pytest.mark.parametrize("descending", [False, True])
def test_pages_walk_every_row_exactly_once(database_roles: None, descending: bool) -> None:
    # (group, id) is the key; groups repeat, so the walk depends on the second column too.
    rows = [(n % 7, f"id-{n:03}") for n in range(250)]
    table = values(column("grp", Integer), column("id", String), name="things").data(rows)
    query = select(table.c.grp, table.c.id)
    key = [table.c.grp, table.c.id]

    async def walk() -> tuple[list[tuple[int, str]], int]:
        engine = create_database_engine(load_settings())
        seen: list[tuple[int, str]] = []
        pages = 0
        cursor: str | None = None
        try:
            async with engine.connect() as connection:
                while True:
                    page, cursor = await paginate(
                        connection,
                        query,
                        key,
                        PageParams(limit=40, cursor=cursor),
                        query_id=QUERY,
                        descending=descending,
                    )
                    seen += [(row.grp, row.id) for row in page]
                    pages += 1
                    if cursor is None:
                        return seen, pages
        finally:
            await engine.dispose()

    seen, pages = asyncio.run(walk())

    assert seen == sorted(rows, reverse=descending)
    assert pages == 7  # 6 full pages of 40, then 10 rows
