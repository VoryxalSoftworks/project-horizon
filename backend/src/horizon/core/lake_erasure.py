"""Delete every object of a tenant from the lake (issue #462, ADR-0028).

Nothing in the store limits the job to one tenant. `_page` is the one place that names what goes: keys that start with
the prefix of the `TenantContext`, checked again one by one. The bucket keeps old versions for 7 days and its
lifecycle removes them; no identity may delete a version (infra/lake/policies/offboard.json).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable

from horizon.core.lake import InvalidLakePath, LakeLayout
from horizon.core.platform.object_storage import ListedObject, ListingPage, ObjectStorage
from horizon.core.tenancy import TenantContext


async def count_objects(storage: ObjectStorage, context: TenantContext) -> dict[str, dict[str, int]]:
    """How many objects and bytes the tenant has under each top-level prefix, `raw` for one."""
    found: dict[str, dict[str, int]] = {}
    async for page in _pages(storage, context):
        for each in page:
            prefix = each.key.split("/")[1]
            held = found.setdefault(prefix, {"objects": 0, "bytes": 0})
            held["objects"] += 1
            held["bytes"] += each.size
    return found


async def erase_objects(
    storage: ObjectStorage, context: TenantContext, before_each: Callable[[], Awaitable[None]]
) -> int:
    """Delete the tenant's objects, a listing page (1,000 at most) at a time, and return how many there were.
    `before_each` runs before each page and stops the erasure by raising. Safe to repeat."""
    erased = 0
    async for page in _pages(storage, context):
        await before_each()
        await storage.delete_many([each.key for each in page])
        erased += len(page)
    return erased


async def _pages(storage: ObjectStorage, context: TenantContext) -> AsyncIterator[list[ListedObject]]:
    """The tenant's objects in the order of their keys, never held whole. An empty page is not the end: the store says
    when there is no more."""
    more: str | None = None
    while True:
        page = await _page(storage, context, more)
        if page.objects:
            yield page.objects
        if page.more is None:
            return
        more = page.more


async def _page(storage: ObjectStorage, context: TenantContext, more: str | None) -> ListingPage:
    root = LakeLayout(context).root  # tenant=<id>/
    page = await storage.page(root, more)
    if not all(each.key.startswith(root) for each in page.objects):
        raise InvalidLakePath("the store listed an object outside the tenant's prefix: nothing of this page is deleted")
    return page


async def lingers(storage: ObjectStorage, context: TenantContext) -> bool:
    """Whether an old version, a delete marker or an unfinished upload of the tenant is still there."""
    return await storage.lingers(LakeLayout(context).root)
