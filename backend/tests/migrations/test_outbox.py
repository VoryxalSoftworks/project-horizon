"""The transactional outbox (issue #101), on a migrated throwaway database: an event is written with its tenant
in the caller's transaction, once per event id, and other tenants never see it. Run `make up` first, then
`pytest -m integration`."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import text
from test_ingestion import new_tenant, runtime

from horizon.core.db_roles import WORKER
from horizon.core.outbox import write_event
from horizon.core.tenancy import TenantContext

pytestmark = pytest.mark.integration
TOPIC = "forecasting.run_completed"


def test_an_event_is_written_once_with_its_tenant(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme, globex = await new_tenant(tenants, "acme"), await new_tenant(tenants, "globex")
        event_id = uuid.uuid4()
        async with runtime(WORKER) as (work, _):
            async with work.transaction(acme) as connection:
                assert await write_event(connection, acme, event_id, TOPIC, {"run_id": "r1", "rows": 3})
                assert not await write_event(connection, acme, event_id, TOPIC, {"run_id": "other"})
            async with work.transaction(acme) as connection:
                rows = (await connection.execute(text("SELECT tenant_id, topic, payload FROM core.outbox"))).all()
            assert [tuple(row) for row in rows] == [(acme.tenant_id, TOPIC, {"run_id": "r1", "rows": 3})]
            async with work.transaction(globex) as connection:
                assert (await connection.execute(text("SELECT count(*) FROM core.outbox"))).scalar() == 0
                # the same id is another event in another tenant
                assert await write_event(connection, globex, event_id, TOPIC, {"run_id": "r2"})

    asyncio.run(scenario())


def test_an_event_rolls_back_with_its_transaction(migrated: str, tenants: list[TenantContext]) -> None:
    async def scenario() -> None:
        acme = await new_tenant(tenants, "acme")
        async with runtime(WORKER) as (work, _):
            with pytest.raises(RuntimeError):
                async with work.transaction(acme) as connection:
                    await write_event(connection, acme, uuid.uuid4(), TOPIC, {"run_id": "r1"})
                    raise RuntimeError("the change failed")
            async with work.transaction(acme) as connection:
                assert (await connection.execute(text("SELECT count(*) FROM core.outbox"))).scalar() == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("topic", ["run_completed", "Forecasting.run", "forecasting.", "forecasting run.done"])
def test_a_topic_is_a_dotted_name(topic: str) -> None:
    async def scenario() -> None:
        await write_event(None, TenantContext(uuid.uuid4()), uuid.uuid4(), topic, {})  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="topic"):
        asyncio.run(scenario())
