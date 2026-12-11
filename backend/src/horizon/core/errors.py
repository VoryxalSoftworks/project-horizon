"""Base of Horizon's typed errors.

Modules raise subclasses from `domain/errors.py` instead of returning error codes. Each subclass names a
stable `code`; the HTTP layer maps them to responses (Problem Details arrive with the API conventions).
"""

from __future__ import annotations

from typing import ClassVar


class HorizonError(Exception):
    """A failure the caller can act on. Messages never contain business values or personal data."""

    code: ClassVar[str] = "internal_error"
