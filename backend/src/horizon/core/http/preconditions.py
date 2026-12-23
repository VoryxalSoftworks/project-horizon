"""`ETag` and `If-Match` for resources that can change (09-api-design §3.5).

A `GET` of the resource answers its `ETag`, and a change sends it back in `If-Match`. The change then happens only to
the version its caller saw: `412 precondition_failed` when it is another one by now, `428 precondition_required`
without the header. Check it under a lock on the resource, in the transaction of the change.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header

from horizon.core.http.errors import PreconditionFailed, PreconditionRequired, raises


@dataclass(frozen=True, slots=True)
class Precondition:
    """The versions an `If-Match` names, as the header has them: quoted tags, or `*` for any version."""

    tags: frozenset[str]

    def check(self, tag: str) -> None:
        """`tag` is the resource's current version, without quotes. A weak tag (`W/"…"`) never matches (RFC 9110)."""
        if "*" not in self.tags and quoted(tag) not in self.tags:
            raise PreconditionFailed("the resource is no longer the version that If-Match names: read it again")


def quoted(tag: str) -> str:
    """A version as an `ETag` header value."""
    return f'"{tag}"'


@raises(PreconditionRequired, PreconditionFailed)
async def _if_match(
    header: Annotated[
        str | None,
        Header(alias="If-Match", description="The ETag of the version the change was made from (09-api-design §3.5)"),
    ] = None,
) -> Precondition:
    tags = frozenset(part.strip() for part in (header or "").split(",")) - {""}
    if not tags:
        raise PreconditionRequired("send the resource's ETag in If-Match")
    return Precondition(tags)


IfMatch = Annotated[Precondition, Depends(_if_match)]
