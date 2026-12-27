"""Adding up a tenant's listing (issue #319): pages, a listing that stops, and a page that is not the tenant's."""

from __future__ import annotations

import asyncio
import uuid

import pytest

from horizon.core.lake import InvalidLakePath
from horizon.core.lake_size import Listed, stored_bytes
from horizon.core.platform.object_storage import ListedObject, ListingPage, ObjectStorageError
from horizon.core.tenancy import TenantContext

ACME = TenantContext(uuid.uuid4())


class Pages:
    """A store of five pages with 10 bytes each but the third, which is empty. `fails` is a page it does not answer."""

    def __init__(self, fails: int | None = None, key: str | None = None) -> None:
        self.fails, self.key = fails, key
        self.asked: list[int] = []

    async def page(self, prefix: str, more: str | None) -> ListingPage:
        at = int(more or 0)
        self.asked.append(at)
        if at == self.fails:
            raise ObjectStorageError("no answer")
        found = [] if at == 2 else [ListedObject(self.key or f"{prefix}raw/{at}", 10)]
        return ListingPage(found, str(at + 1) if at < 4 else None)


def count(store: Pages, start: Listed, seen: list[Listed]) -> int:
    return asyncio.run(stored_bytes(store, ACME, start=start, reached=seen.append))  # type: ignore[arg-type]


def test_every_page_is_added_also_after_an_empty_one() -> None:
    store, seen = Pages(), list[Listed]()
    assert count(store, Listed(), seen) == 40
    assert seen == [Listed(10, "1"), Listed(20, "2"), Listed(20, "3"), Listed(30, "4")]


def test_a_stopped_listing_goes_on_from_where_it_was() -> None:
    seen: list[Listed] = []
    with pytest.raises(ObjectStorageError):
        count(Pages(fails=3), Listed(), seen)
    store = Pages()
    assert count(store, seen[-1], seen) == 40
    assert store.asked == [3, 4]


def test_a_place_that_the_store_refuses_begins_the_listing_again() -> None:
    seen: list[Listed] = []
    with pytest.raises(ObjectStorageError):
        count(Pages(fails=3), Listed(20, "3"), seen)
    assert seen == [Listed()]


def test_a_page_with_a_key_of_another_tenant_is_not_counted() -> None:
    with pytest.raises(InvalidLakePath):
        count(Pages(key=f"tenant={uuid.uuid4()}/raw/a"), Listed(), [])
