"""`If-Match` (09-api-design §3.5): which versions a change accepts."""

from __future__ import annotations

import asyncio

import pytest

from horizon.core.http.errors import PreconditionFailed, PreconditionRequired
from horizon.core.http.preconditions import _if_match


@pytest.mark.parametrize("header", ['"v1"', '"v0", "v1"', "*"])
def test_a_named_version_passes(header: str) -> None:
    asyncio.run(_if_match(header)).check("v1")


@pytest.mark.parametrize("header", ['"v0"', "v1", 'W/"v1"'])
def test_another_an_unquoted_or_a_weak_version_fails(header: str) -> None:
    with pytest.raises(PreconditionFailed):
        asyncio.run(_if_match(header)).check("v1")


@pytest.mark.parametrize("header", [None, "", " , "])
def test_no_version_is_refused(header: str | None) -> None:
    with pytest.raises(PreconditionRequired):
        asyncio.run(_if_match(header))
