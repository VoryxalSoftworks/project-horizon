"""Cursor pagination for every list endpoint (09-api-design §3.1).

A list endpoint takes `?limit=` (1 to 1,000, default 100) and `?cursor=`, and answers a `CursorPage`:
`{items, next_cursor}`, where `next_cursor` is null on the last page. Pages are keyset pages: the query orders
by a unique key and the next page starts after the last row's key, so a page costs the same at any depth and
concurrent writes never shift rows between pages (offset pagination is not offered).

The cursor is opaque to clients: base64url of `{version, query, key}`, where `query` is a digest of what the
page lists (the endpoint, its filter and its order). It is not signed: it can only ask for rows of the caller's
own tenant, which RLS enforces whatever it holds. A cursor that does not decode, or comes from another query,
is `400 invalid_cursor`.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from fastapi import Query
from pydantic import BaseModel
from sqlalchemy import Row, Select, tuple_
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql import ColumnElement

from horizon.core.http.errors import InvalidCursor, raises

DEFAULT_LIMIT = 100
MAX_LIMIT = 1_000
MAX_CURSOR = 1_024  # characters
_VERSION = 1

KeyValue = int | str | uuid.UUID | datetime | date | Decimal


class CursorPage[T](BaseModel):
    """One page of a list. `next_cursor` is null on the last page."""

    items: list[T]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class PageParams:
    limit: int
    cursor: str | None


@raises(InvalidCursor)
async def page_params(
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    cursor: str | None = Query(None, min_length=1, max_length=MAX_CURSOR),
) -> PageParams:
    """The `limit` and `cursor` query parameters of a list endpoint."""
    return PageParams(limit=limit, cursor=cursor)


def _encode_value(value: KeyValue) -> list[str]:
    # Tagged, so a value decodes to the type the column compares with. bool is refused: it is an int subclass.
    match value:
        case bool():
            raise TypeError("a keyset value is never a bool")
        case int():
            return ["i", str(value)]
        case str():
            return ["s", value]
        case uuid.UUID():
            return ["u", str(value)]
        case datetime():
            if value.tzinfo is None:
                raise TypeError("a keyset datetime is timezone-aware")
            return ["t", value.isoformat()]
        case date():
            return ["d", value.isoformat()]
        case Decimal():
            return ["n", str(value)]
    raise TypeError(f"a keyset value cannot be a {type(value).__name__}")


def _decimal(text: str) -> Decimal:
    value = Decimal(text)
    if not value.is_finite():
        raise ValueError("a keyset decimal is finite")
    return value


def _datetime(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError("a keyset datetime is timezone-aware")
    return value


def _int(text: str) -> int:
    if len(text) > 20:  # a bigint has at most 20 characters; longer text is not a key, and slow to parse
        raise ValueError("not a bigint")
    return int(text)


_DECODERS: dict[str, Any] = {
    "i": _int,
    "s": str,
    "u": uuid.UUID,
    "t": _datetime,
    "d": date.fromisoformat,
    "n": _decimal,
}
_TYPES: dict[str, type] = {"i": int, "s": str, "u": uuid.UUID, "t": datetime, "d": date, "n": Decimal}


def query_digest(*parts: str) -> str:
    """A digest of what a page lists: the endpoint, its filter and its order, in a canonical text form."""
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()[:32]


def encode_cursor(query: str, key: Sequence[KeyValue]) -> str:
    document = {"v": _VERSION, "q": query, "k": [_encode_value(value) for value in key]}
    raw = json.dumps(document, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def decode_cursor(cursor: str, query: str, types: Sequence[type | None]) -> list[KeyValue]:
    """The key a cursor resumes after. `InvalidCursor` unless it is well formed, of this version and query, and
    holds one value per key column, of that column's type (None: any type)."""
    if len(cursor) > MAX_CURSOR:
        raise InvalidCursor("the cursor is not valid for this list")
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        document = json.loads(raw)
        if not isinstance(document, dict) or document.get("v") != _VERSION or document.get("q") != query:
            raise ValueError
        key = document["k"]
        if not isinstance(key, list) or len(key) != len(types):
            raise ValueError
        values: list[KeyValue] = []
        for entry, expected in zip(key, types, strict=True):
            if not (isinstance(entry, list) and len(entry) == 2 and all(isinstance(part, str) for part in entry)):
                raise ValueError
            tag, text = entry
            if expected is not None and not issubclass(_TYPES[tag], expected):
                raise ValueError
            values.append(_DECODERS[tag](text))
        return values
    except (binascii.Error, ValueError, TypeError, KeyError, ArithmeticError, RecursionError):
        # Anything a tampered cursor can raise while decoding is the same answer, never a 500.
        raise InvalidCursor("the cursor is not valid for this list") from None


async def paginate(
    connection: AsyncConnection,
    query: Select[Any],
    key: Sequence[ColumnElement[Any]],
    params: PageParams,
    *,
    query_id: str,
    descending: bool = False,
) -> tuple[list[Row[Any]], str | None]:
    """One keyset page of `query`, ordered by `key` (columns that are unique together and never null), and the
    cursor of the next page. `query` has no ORDER BY or LIMIT of its own. Back `key` with an index that leads
    with `tenant_id` and continues with these columns, so each page is an index range scan."""
    columns = list(key)
    if params.cursor is not None:
        after = decode_cursor(params.cursor, query_id, [_python_type(column) for column in columns])
        bound = tuple_(*columns)
        query = query.where(bound < tuple_(*after) if descending else bound > tuple_(*after))
    order = [column.desc() if descending else column.asc() for column in columns]
    rows = list((await connection.execute(query.order_by(*order).limit(params.limit + 1))).all())
    if len(rows) <= params.limit:
        return rows, None
    rows = rows[: params.limit]
    last = rows[-1]._mapping
    return rows, encode_cursor(query_id, [last[column] for column in columns])


def _python_type(column: ColumnElement[Any]) -> type | None:
    """The Python type a column compares with; None when the column type does not say."""
    try:
        python_type: type = column.type.python_type
    except NotImplementedError:
        return None
    return python_type
