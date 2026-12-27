"""How a value goes into a hash: its length first, so that no value can spill into the next, and a mark of its own for
none. The migration of issue #498 writes the same bytes in SQL. Never change it: every stored digest depends on it."""

from __future__ import annotations

NULL = b"\xff\xff\xff\xff"


def field(value: str | bytes | None) -> bytes:
    if value is None:
        return NULL
    encoded = value.encode() if isinstance(value, str) else value
    return len(encoded).to_bytes(4, "big") + encoded
