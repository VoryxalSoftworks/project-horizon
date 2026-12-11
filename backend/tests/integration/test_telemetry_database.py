"""Database spans against the real PostgreSQL of the local stack (issue #74). Run `make up` first, then
`uv run --directory backend pytest -m integration`."""

import asyncio

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from horizon.core.database import database_url
from horizon.core.settings import load_settings

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("database_roles")]  # API role

BUSINESS_VALUE = "sku-0042 at 19.90"  # stands in for a quantity or price that must never reach a trace


async def query_with_a_parameter() -> None:
    engine = create_async_engine(database_url(load_settings()))
    try:
        async with engine.connect() as connection:
            result = await connection.execute(text("SELECT CAST(:value AS text)"), {"value": BUSINESS_VALUE})
            assert result.scalar_one() == BUSINESS_VALUE
    finally:
        await engine.dispose()


def test_asyncpg_query_makes_a_db_span_without_parameters(spans: InMemorySpanExporter) -> None:
    asyncio.run(query_with_a_parameter())

    db_spans = [span for span in spans.get_finished_spans() if span.kind is SpanKind.CLIENT]
    query = next(span for span in db_spans if "CAST" in str((span.attributes or {}).get("db.statement", "")))
    assert query.attributes is not None
    assert query.attributes["db.system"] == "postgresql"
    assert query.attributes["db.name"] == "horizon"
    for span in db_spans:
        assert BUSINESS_VALUE not in str(dict(span.attributes or {})), span.name
