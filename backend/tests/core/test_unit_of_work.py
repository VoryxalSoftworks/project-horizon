"""The unit of work refuses to run without a tenant context, before it takes a connection."""

import asyncio
import time
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from horizon.core.database import create_database_engine
from horizon.core.ids import uuid7
from horizon.core.settings import load_settings
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import TenantContextMissing, UnitOfWork


class NoEngine:
    def begin(self) -> None:
        raise AssertionError("a connection was taken")


@pytest.mark.parametrize("context", [None, "0192f1c4-0000-7000-8000-000000000000"])
def test_a_transaction_without_tenant_context_fails_closed(context: object) -> None:
    unit_of_work = UnitOfWork(cast(AsyncEngine, NoEngine()))

    async def run() -> None:
        async with unit_of_work.transaction(cast(TenantContext, context)):
            raise AssertionError("ran without a tenant")

    with pytest.raises(TenantContextMissing):
        asyncio.run(run())


def test_uuid7_has_version_7_and_the_rfc_variant() -> None:
    value = uuid7()
    assert value.version == 7
    assert value.variant == "specified in RFC 4122"


def test_uuid7_is_ordered_by_time_and_unique() -> None:
    earlier = uuid7()
    time.sleep(0.002)
    later = uuid7()
    assert earlier < later
    assert len({uuid7() for _ in range(10_000)}) == 10_000


def test_the_engine_has_a_bounded_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HORIZON_PG_POOL_SIZE", "7")
    monkeypatch.setenv("HORIZON_PG_POOL_MAX_OVERFLOW", "2")
    engine = create_database_engine(load_settings())
    try:
        assert engine.pool.size() == 7  # type: ignore[attr-defined]
        assert engine.pool._max_overflow == 2  # type: ignore[attr-defined]
    finally:
        asyncio.run(engine.dispose())


def test_database_errors_never_carry_the_values(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_database_engine(load_settings())
    try:
        assert engine.sync_engine.hide_parameters
    finally:
        asyncio.run(engine.dispose())
