"""How many bytes a tenant has in the lake (issue #319), from the listing of its prefix: no object is opened.

The listing shows what is there now. Old versions and unfinished uploads are not in it: the bucket keeps them for 7 days
at most, by the platform's choice, and the worker may not list them.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from horizon.core.lake import tenant_page
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext


@dataclass(frozen=True, slots=True)
class Listed:
    """How far a listing went: the bytes so far, and what asks for the page after them (None: the first one)."""

    size: int = 0
    more: str | None = None


async def stored_bytes(
    storage: ObjectStorage, context: TenantContext, *, start: Listed, reached: Callable[[Listed], None]
) -> int:
    """The bytes of the tenant's objects, a page of 1,000 at a time. `reached` is told after each page but the last, and
    a listing that stopped goes on from there with `start`. When the first page after `start` fails, whatever the
    reason, `reached` is told to begin again: the store may not know that place any more. Raises
    `ObjectStorageError`."""
    at = start
    while True:
        try:
            page = await tenant_page(storage, context, at.more)
        except Exception:
            if at is start and at.more is not None:
                reached(Listed())
            raise
        size = at.size + sum(each.size for each in page.objects)
        if page.more is None:
            return size
        at = Listed(size, page.more)
        reached(at)
