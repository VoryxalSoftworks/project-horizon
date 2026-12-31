"""Reading a tenant's data under a support access (issue #551, ADR-0034): the one module of the console that does.

`record` first has the read written into the tenant's log, and only `Record.transaction` then reads: read-only, of this
tenant, naming that record. The views of the schema `support` answer to nothing else. The database checks the
approval, the time, the person and the record again at every statement, so nothing here has to be trusted. The numbers,
which are in ClickHouse, open with a key that the same transaction gives (`horizon_console.support_numbers`).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    ColumnElement,
    Date,
    DateTime,
    Float,
    Integer,
    MetaData,
    RowMapping,
    Select,
    SmallInteger,
    Table,
    Text,
    Time,
    Uuid,
    func,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.api import Actor
from horizon.modules.tenancy import api as tenancy

RECORD_SETTING = "app.support_read"
STATEMENT_TIMEOUT = "5s"  # the longest a read goes on after the access ended


class View(StrEnum):
    """What support may look at: the views of the schema `support` (migrations 20261229_1900_support_access,
    20261230_1900_support_access_lists and 20261231_2000_support_access_numbers)."""

    FORECAST_RUNS = "forecast_runs"
    DATA_LOADS = "data_loads"
    DATA_QUALITY = "data_quality"
    PLAN_VERSIONS = "plan_versions"
    FORECAST_SCHEDULES = "forecast_schedules"
    SETTINGS = "settings"
    AGENTS = "agents"
    SOURCE_MAPPINGS = "source_mappings"
    SOURCE_MAPPING_VERSIONS = "source_mapping_versions"
    WEBHOOKS = "webhooks"
    WEBHOOK_DELIVERIES = "webhook_deliveries"
    RUN_NUMBERS = "run_numbers"
    PLAN_NUMBERS = "plan_numbers"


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
plans = Table(
    View.PLAN_VERSIONS.value,
    _metadata,
    Column("id", Uuid, primary_key=True),
    Column("scope", Text),
    Column("version", Integer),
    Column("name", Text),
    Column("status", Text),
    Column("revision", Integer),
    Column("run_id", Uuid),
    Column("based_on", Uuid),
    Column("created_at", DateTime(timezone=True)),
    Column("submitted_at", DateTime(timezone=True)),
    Column("review_due_at", DateTime(timezone=True)),
    Column("published_at", DateTime(timezone=True)),
    Column("freezes_at", DateTime(timezone=True)),
    Column("superseded_at", DateTime(timezone=True)),
    Column("frozen_at", DateTime(timezone=True)),
)
schedules = Table(
    View.FORECAST_SCHEDULES.value,
    _metadata,
    Column("scope", Text, primary_key=True),
    Column("every", Text),
    Column("weekday", SmallInteger),
    Column("at_time", Time),
    Column("time_zone", Text),
    Column("paused", Boolean),
    Column("created_at", DateTime(timezone=True)),
    Column("updated_at", DateTime(timezone=True)),
    Column("next_start_at", DateTime(timezone=True)),
    Column("failed_starts", SmallInteger),
)
settings = Table(
    View.SETTINGS.value,
    _metadata,
    Column("referential_integrity", Text),
    Column("quality_changed_at", DateTime(timezone=True)),
    Column("a_share", Float),
    Column("b_share", Float),
    Column("x_limit", Float),
    Column("y_limit", Float),
    Column("service_levels", JSONB),
    Column("segmentation_changed_at", DateTime(timezone=True)),
    Column("lead_time_days", Float),
    Column("lead_time_deviation_days", Float),
    Column("review_days", Float),
    Column("inventory_changed_at", DateTime(timezone=True)),
)
agents = Table(
    View.AGENTS.value,
    _metadata,
    Column("id", Uuid, primary_key=True),
    Column("name", Text),
    Column("status", Text),
    Column("version", Text),
    Column("created_at", DateTime(timezone=True)),
    Column("enrolment_expires_at", DateTime(timezone=True)),
    Column("certificate_expires_at", DateTime(timezone=True)),
    Column("last_seen_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
)
mappings = Table(
    View.SOURCE_MAPPINGS.value,
    _metadata,
    Column("id", Uuid, primary_key=True),
    Column("agent_id", Uuid),
    Column("name", Text),
    Column("dataset", Text),
    Column("feeds", Text),
    Column("status", Text),
    Column("latest_version", Integer),
    Column("approved_version", Integer),
    Column("created_at", DateTime(timezone=True)),
    Column("run_version", Integer),
    Column("run_code", Text),
    Column("run_database_code", Text),
    Column("ran_at", DateTime(timezone=True)),
    Column("read_through", Date),
)
mapping_versions = Table(
    View.SOURCE_MAPPING_VERSIONS.value,
    _metadata,
    Column("mapping_id", Uuid, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("created_at", DateTime(timezone=True)),
    Column("approved_at", DateTime(timezone=True)),
    Column("definition", JSONB),
)
webhooks = Table(
    View.WEBHOOKS.value,
    _metadata,
    Column("id", Uuid, primary_key=True),
    Column("host", Text),
    Column("events", ARRAY(Text)),
    Column("created_at", DateTime(timezone=True)),
    Column("failing_since", DateTime(timezone=True)),
    Column("disabled_at", DateTime(timezone=True)),
)
deliveries = Table(
    View.WEBHOOK_DELIVERIES.value,
    _metadata,
    Column("id", Uuid, primary_key=True),
    Column("webhook_id", Uuid),
    Column("event_id", Uuid),
    Column("event_type", Text),
    Column("event_at", DateTime(timezone=True)),
    Column("status", Text),
    Column("attempts", SmallInteger),
    Column("next_attempt_at", DateTime(timezone=True)),
    Column("response_status", SmallInteger),
    Column("error_code", Text),
    Column("created_at", DateTime(timezone=True)),
    Column("finished_at", DateTime(timezone=True)),
)
run_numbers = Table(
    View.RUN_NUMBERS.value,
    _metadata,
    Column("id", Uuid, primary_key=True),
    Column("snapshot_id", Uuid),
    Column("horizon", Integer),
    Column("keys", JSONB),
    Column("bucket", Text),
    Column("loaded_at", DateTime(timezone=True)),
    Column("pruned_at", DateTime(timezone=True)),
)
plan_numbers = Table(
    View.PLAN_NUMBERS.value,
    _metadata,
    Column("id", Uuid, primary_key=True),
    Column("run_id", Uuid),
    Column("revision", Integer),
    Column("first_period", Date),
    Column("periods", Integer),
    Column("bucket", Text),
    Column("demand_types", ARRAY(Text)),
    Column("by_code", Boolean),
    Column("loaded_at", DateTime(timezone=True)),
    Column("failure_code", Text),
    Column("failed_at", DateTime(timezone=True)),
    Column("applied_seq", Integer),
    Column("last_seq", Integer),
    Column("folded_seq", Integer),
    Column("failed_seqs", ARRAY(Integer)),
)
Found = tuple[list[RowMapping], str | None]  # one page, and the cursor of the next


@dataclass(frozen=True, slots=True)
class Record:
    """A read that the tenant's log has. The database answers to it for some seconds, while the access is open."""

    unit_of_work: UnitOfWork
    context: TenantContext
    view: View
    event_id: UUID

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncConnection]:
        """A transaction in which `view` answers. Raises `SupportAccessWrongState` when the database refuses."""
        async with self.unit_of_work.transaction(self.context) as connection:
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            await connection.execute(
                select(
                    func.set_config(RECORD_SETTING, str(self.event_id), True),
                    func.set_config("statement_timeout", STATEMENT_TIMEOUT, True),
                )
            )
            if await connection.scalar(select(func.support.reading(self.view.value))) is None:
                # The access ended since the record, or the record was not found: never an empty answer, which would say
                # that the tenant has nothing.
                raise tenancy.SupportAccessWrongState("the access is not open")
            yield connection


@dataclass(frozen=True, slots=True)
class Reader:
    """A platform admin with an access of a tenant, which may be over: the database decides."""

    unit_of_work: UnitOfWork
    context: TenantContext
    access_id: UUID
    actor: Actor

    async def record(self, view: View, item: UUID | None = None, series: str | None = None) -> Record:
        """Write the read into the tenant's log. Raises what `record_support_read` does."""
        event_id = await tenancy.record_support_read(
            self.unit_of_work, self.context, self.access_id, view.value, item, actor=self.actor, series=series
        )
        return Record(self.unit_of_work, self.context, view, event_id)

    @asynccontextmanager
    async def reading(self, view: View, item: UUID | None = None) -> AsyncIterator[AsyncConnection]:
        """A transaction in which `view` answers. The tenant's log has the read before anything is read. Raises what
        `record` and `Record.transaction` do."""
        record = await self.record(view, item)
        async with record.transaction() as connection:
            yield connection

    async def _page(
        self,
        view: View,
        query: Select[Any],
        key: list[ColumnElement[Any]],
        page: PageParams,
        *,
        of: UUID | None = None,
        descending: bool = True,
    ) -> Found:
        """One page of a view, in the order that the view has inside; `of` an item, when the query is about one."""
        digest = query_digest(f"support-{view.value.replace('_', '-')}", *([] if of is None else [str(of)]))
        async with self.reading(view, of) as connection:
            rows, cursor = await paginate(connection, query, key, page, query_id=digest, descending=descending)
        return [row._mapping for row in rows], cursor

    async def forecast_runs(self, page: PageParams) -> Found:
        """The newest first, without their settings."""
        shown = [each for each in runs.c if each.name != "configuration"]
        return await self._page(View.FORECAST_RUNS, select(*shown), [runs.c.created_at, runs.c.id], page)

    async def forecast_run(self, run_id: UUID) -> RowMapping | None:
        async with self.reading(View.FORECAST_RUNS, run_id) as connection:
            row = (await connection.execute(select(runs).where(runs.c.id == run_id))).one_or_none()
        return None if row is None else row._mapping

    async def data_loads(self, page: PageParams) -> Found:
        """The newest first. The ids of uploads are in the order of their time."""
        return await self._page(View.DATA_LOADS, select(loads), [loads.c.id], page)

    async def quality_report(self, batch_id: UUID) -> RowMapping | None:
        async with self.reading(View.DATA_QUALITY, batch_id) as connection:
            row = (await connection.execute(select(quality).where(quality.c.batch_id == batch_id))).one_or_none()
        return None if row is None else row._mapping

    async def plan_versions(self, page: PageParams) -> Found:
        """The newest first."""
        return await self._page(View.PLAN_VERSIONS, select(plans), [plans.c.created_at, plans.c.id], page)

    async def forecast_schedules(self, page: PageParams) -> Found:
        """By scope."""
        return await self._page(View.FORECAST_SCHEDULES, select(schedules), [schedules.c.scope], page, descending=False)

    async def settings(self) -> RowMapping:
        """What the tenant saved; null where it saved nothing."""
        async with self.reading(View.SETTINGS) as connection:
            row = (await connection.execute(select(settings))).one_or_none()
        if row is None:  # there is one for each tenant: the access ended since `reading` asked
            raise tenancy.SupportAccessWrongState("the access is not open")
        return row._mapping

    async def agents(self, page: PageParams) -> Found:
        """The newest first, by their ids, as the lists below."""
        return await self._page(View.AGENTS, select(agents), [agents.c.id], page)

    async def source_mappings(self, page: PageParams) -> Found:
        return await self._page(View.SOURCE_MAPPINGS, select(mappings), [mappings.c.id], page)

    async def source_mapping_versions(self, mapping_id: UUID, page: PageParams) -> Found:
        """What each version of one mapping says, the newest first, without the values of filters and constants."""
        query = select(mapping_versions).where(mapping_versions.c.mapping_id == mapping_id)
        key: list[ColumnElement[Any]] = [mapping_versions.c.version]
        return await self._page(View.SOURCE_MAPPING_VERSIONS, query, key, page, of=mapping_id)

    async def webhooks(self, page: PageParams) -> Found:
        return await self._page(View.WEBHOOKS, select(webhooks), [webhooks.c.id], page)

    async def webhook_deliveries(self, page: PageParams) -> Found:
        return await self._page(View.WEBHOOK_DELIVERIES, select(deliveries), [deliveries.c.id], page)
