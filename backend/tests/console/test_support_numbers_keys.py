"""When a key of support access is good only for a part of a look, nothing is shown (issue #596, ADR-0034): an answer
without rows would say that the tenant has none. PostgreSQL and ClickHouse are stood in for."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, cast

import pytest

from horizon.core.clickhouse import ClickHouse
from horizon_console.support_numbers import Numbers, SupportNumbersOpening
from horizon_console.support_reads import Reader, Record, View

ROWS = [{"series": "7"}]


class Recorded:
    """The record of a look, to which PostgreSQL gives a key."""

    view = View.RUN_NUMBERS

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        given = SimpleNamespace(login="synthetic", password="synthetic", key="k1")  # noqa: S106
        yield SimpleNamespace(execute=self._execute(given))

    def _execute(self, given: SimpleNamespace) -> Any:  # noqa: ANN401
        async def execute(*_: object) -> SimpleNamespace:
            return SimpleNamespace(one_or_none=lambda: given)

        return execute


class Store:
    """ClickHouse, where the key is good for the questions of these places."""

    def __init__(self, good: set[int]) -> None:
        self.good = good
        self.asked = 0

    async def query(self, _who: object, sql: str, *_: object) -> list[dict[str, str]]:
        self.asked += 1
        if self.asked not in self.good:
            return []
        return [{"open": "1"}] if "support_run_key" in sql else ROWS


def look(good: set[int]) -> list[Any]:
    numbers = Numbers(cast(Reader, None), cast(ClickHouse, Store(good)))
    return asyncio.run(numbers._ask(cast(Record, Recorded()), "SELECT series FROM support_run_forecast", {}))


def test_a_key_that_is_good_all_the_time_shows_the_rows() -> None:
    assert look({1, 2, 3}) == ROWS


@pytest.mark.parametrize("good", [set[int](), {3}, {2, 3}, {1}, {1, 2}], ids=["never", "late", "later", "died", "end"])
def test_a_key_that_is_good_for_a_part_shows_nothing(good: set[int]) -> None:
    with pytest.raises(SupportNumbersOpening):
        look(good)
