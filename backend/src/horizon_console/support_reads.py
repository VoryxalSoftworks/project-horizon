"""Reading a tenant's data under a support access (issue #551, ADR-0034): the one module of the console that does.

`reading` first has the read written into the tenant's log, and only then opens the transaction that reads: read-only,
of this tenant, naming that record. The views of the schema `support` answer to nothing else. The database checks the
approval, the time, the person and the record again at every statement, so nothing here has to be trusted.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Column,
    Date,
    DateTime,
    Integer,
    MetaData,
    RowMapping,
    Table,
    Text,
    Uuid,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy import api as tenancy

RECORD_SETTING = "app.support_read"
STATEMENT_TIMEOUT = "5s"  # the longest a read goes on after the access ended


class View(StrEnum):
    """What support may look at: the views of the schema `support` (migration 20261229_1900_support_access)."""

    FORECAST_RUNS = "forecast_runs"
    DATA_LOADS = "data_loads"
    DATA_QUALITY = "data_quality"


_metadata = MetaData(schema="support")
runs = Table(
    View.FORECAST_RUNS.value,
    _metadata,
    Column("id", Uuid, primary_key=True),
    Column("scope", Text),
    Column("status", Text),
    Column("error_code", Text),
    Column("as_of", Date),
    Column("horizon", Integer),
    Column("snapshot_id", Uuid),
    Column("inventory_snapshot_id", Uuid),
    Column("configuration", JSONB),
    Column("code_version", Text),
    Column("created_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
    Column("published_at", DateTime(timezone=True)),
)
loads = Table(
    View.DATA_LOADS.value,
    _metadata,
    Column("id", Uuid, primary_key=True),
    Column("filename", Text),
    Column("file_format", Text),
    Column("size", BigInteger),
    Column("status", Text),
    Column("rejection", Text),
    Column("created_at", DateTime(timezone=True)),
    Column("batch_id", Uuid),
    Column("dataset", Text),
    Column("batch_status", Text),
    Column("rows", BigInteger),
    Column("problems", JSONB),
    Column("window_first", Date),
    Column("window_last", Date),
    Column("batch_created_at", DateTime(timezone=True)),
    Column("batch_finished_at", DateTime(timezone=True)),
)
quality = Table(
    View.DATA_QUALITY.value,
    _metadata,
    Column("batch_id", Uuid, primary_key=True),
    Column("grain", JSONB),
    Column("rows", BigInteger),
    Column("findings", JSONB),
    Column("totals", JSONB),
    Column("created_at", DateTime(timezone=True)),
)


@dataclass(frozen=True, slots=True)
class Reader:
    """A platform admin with an access of a tenant, which may be over: the database decides."""

    unit_of_work: UnitOfWork
    context: TenantContext
    access_id: UUID
    actor: Actor

    @asynccontextmanager
    async def reading(self, view: View, item: UUID | None = None) -> AsyncIterator[AsyncConnection]:
        """A transaction in which `view` answers. The tenant's log has the read before anything is read. Raises what
        `record_support_read` does, and `SupportAccessWrongState` when the database refuses."""
        event_id = await tenancy.record_support_read(
            self.unit_of_work, self.context, self.access_id, view.value, item, actor=self.actor
        )
        async with self.unit_of_work.transaction(self.context) as connection:
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            await connection.execute(
                select(
                    func.set_config(RECORD_SETTING, str(event_id), True),
                    func.set_config("statement_timeout", STATEMENT_TIMEOUT, True),
                )
            )
            if await connection.scalar(select(func.support.reading(view.value))) is None:
                # The access ended since the record, or the record was not found: never an empty answer, which would say
                # that the tenant has nothing.
                raise tenancy.SupportAccessWrongState("the access is not open")
            yield connection

    async def forecast_runs(self, page: PageParams) -> tuple[list[RowMapping], str | None]:
        """The newest first, without their settings."""
        shown = [each for each in runs.c if each.name != "configuration"]
        async with self.reading(View.FORECAST_RUNS) as connection:
            rows, cursor = await paginate(
                connection,
                select(*shown),
                [runs.c.created_at, runs.c.id],
                page,
                query_id=query_digest("support-forecast-runs"),
                descending=True,
            )
        return [row._mapping for row in rows], cursor

    async def forecast_run(self, run_id: UUID) -> RowMapping | None:
        async with self.reading(View.FORECAST_RUNS, run_id) as connection:
            row = (await connection.execute(select(runs).where(runs.c.id == run_id))).one_or_none()
        return None if row is None else row._mapping

    async def data_loads(self, page: PageParams) -> tuple[list[RowMapping], str | None]:
        """The newest first. The ids of uploads are in the order of their time."""
        async with self.reading(View.DATA_LOADS) as connection:
            rows, cursor = await paginate(
                connection,
                select(loads),
                [loads.c.id],
                page,
                query_id=query_digest("support-data-loads"),
                descending=True,
            )
        return [row._mapping for row in rows], cursor

    async def quality_report(self, batch_id: UUID) -> RowMapping | None:
        async with self.reading(View.DATA_QUALITY, batch_id) as connection:
            row = (await connection.execute(select(quality).where(quality.c.batch_id == batch_id))).one_or_none()
        return None if row is None else row._mapping
