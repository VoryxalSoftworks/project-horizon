"""Identifiers. UUID version 7 (RFC 9562): time-ordered, so new rows land at the end of a B-tree index
instead of on random pages, which keeps inserts cheap as a table grows."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from uuid import UUID

_RAND_A = (1 << 12) - 1
_RAND_B = (1 << 62) - 1


def uuid7() -> UUID:
    """A new UUIDv7: 48 bits of Unix milliseconds, then 74 random bits. Ordered by time across milliseconds."""
    milliseconds = time.time_ns() // 1_000_000 & ((1 << 48) - 1)
    random = int.from_bytes(os.urandom(10), "big")
    value = milliseconds << 80 | 0x7 << 76 | (random >> 62 & _RAND_A) << 64 | 0b10 << 62 | (random & _RAND_B)
    return UUID(int=value)


def made_at(identifier: UUID) -> datetime:
    """When a uuid7 was made: its first 48 bits are Unix milliseconds."""
    return datetime.fromtimestamp((identifier.int >> 80) / 1000, tz=UTC)
