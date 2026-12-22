"""A refusal of a series read that a later attempt may not get is a 503 `serving_busy`; any other stays an error."""

from __future__ import annotations

import asyncio
import uuid
from typing import cast

import pytest

from horizon.core.clickhouse import UNREACHABLE, ClickHouseError, Serving
from horizon.core.http.errors import ServingBusy
from horizon.core.tenancy import TenantContext
from horizon.modules.forecasting.infrastructure import serving_reads


class Refusing:
    def __init__(self, code: int) -> None:
        self.code = code

    async def query(self, *_: object) -> list[dict[str, object]]:
        raise ClickHouseError(self.code, "REFUSED")


def series(code: int) -> None:
    serving = cast("Serving", Refusing(code))
    asyncio.run(serving_reads.list_series(serving, TenantContext(uuid.uuid4()), uuid.uuid4(), 0, 10, None))


@pytest.mark.parametrize("code", [202, 159, UNREACHABLE])  # the user's concurrent-query cap, a timeout, no answer
def test_a_busy_serving_store_is_503(code: int) -> None:
    with pytest.raises(ServingBusy):
        series(code)


def test_a_query_error_is_not_hidden() -> None:
    with pytest.raises(ClickHouseError):
        series(62)  # a syntax error: a bug, not a busy store
