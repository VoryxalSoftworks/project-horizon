"""Reads of the serving store (ClickHouse) for a request."""

from __future__ import annotations

from collections.abc import Mapping

from horizon.core.clickhouse import RETRYABLE, ClickHouseError, Row, Serving, Value
from horizon.core.http.errors import ServingBusy
from horizon.core.tenancy import TenantContext


async def query_serving(serving: Serving, context: TenantContext, sql: str, params: Mapping[str, Value]) -> list[Row]:
    """`serving.query`, with the refusals a later attempt may not get answered as `ServingBusy` (503)."""
    try:
        return await serving.query(context, sql, params)
    except ClickHouseError as error:
        if error.code in RETRYABLE:
            raise ServingBusy("the serving store did not answer; try again") from error
        raise
