"""The `billing.terms`, `billing.plan_changes`, `billing.invoices` and `billing.invoice_lines` tables (migration
d4f8a1c36b72). A trigger writes `plan_changes`."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    Column,
    Date,
    DateTime,
    Integer,
    MetaData,
    SmallInteger,
    Table,
    Text,
    Uuid,
    func,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams, paginate, query_digest
from horizon.core.ids import uuid7
from horizon.modules.billing.domain.invoices import (
    Calculation,
    InvoiceStatus,
    Line,
    LineKind,
    PlanState,
    ReviewReason,
)
from horizon.modules.billing.domain.prices import Terms
from horizon.modules.billing.domain.usage import next_month

_metadata = MetaData(schema="billing")

terms_table = Table(
    "terms",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("first_month", Date, nullable=False),
    Column("last_month", Date),
    Column("payment_days", SmallInteger, nullable=False),
    Column("negotiated_plan", Text),
    Column("monthly_fee", BigInteger),
    Column("extra_block", BigInteger),
    Column("extra_seat", BigInteger),
    Column("updated_at", DateTime(timezone=True)),
)
plan_changes = Table(
    "plan_changes",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("changed_at", DateTime(timezone=True), primary_key=True),
    Column("plan", Text, nullable=False),
    Column("active_series_limit", Integer),
    Column("planner_seats_limit", Integer),
)
invoices = Table(
    "invoices",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("id", Uuid, primary_key=True),
    Column("month", Date, nullable=False),
    Column("status", Text, nullable=False),
    Column("review_reason", Text),
    Column("plan", Text),
    Column("series_peak", BigInteger),
    Column("series_limit", BigInteger),
    Column("seats_limit", BigInteger),
    Column("currency", Text),
    Column("total", BigInteger),
    Column("issued_at", DateTime(timezone=True)),
    Column("due_on", Date),
    Column("created_at", DateTime(timezone=True)),
)
invoice_lines = Table(
    "invoice_lines",
    _metadata,
    Column("tenant_id", Uuid, primary_key=True),
    Column("invoice_id", Uuid, primary_key=True),
    Column("position", SmallInteger, primary_key=True),
    Column("kind", Text, nullable=False),
    Column("plan", Text, nullable=False),
    Column("first_day", Date, nullable=False),
    Column("last_day", Date, nullable=False),
    Column("quantity", Integer, nullable=False),
    Column("unit_price", BigInteger, nullable=False),
    Column("amount", BigInteger, nullable=False),
)
_TERMS = ("first_month", "last_month", "payment_days", "negotiated_plan", "monthly_fee", "extra_block", "extra_seat")


@dataclass(frozen=True, slots=True)
class Invoice:
    """`lines` is empty for one that is held, and in a list."""

    id: UUID
    month: date
    status: InvoiceStatus
    review_reason: ReviewReason | None
    plan: str | None  # at the month's end
    series_peak: int | None
    series_limit: int | None
    seats_limit: int | None
    currency: str
    total: int | None  # centavos
    issued_at: datetime | None
    due_on: date | None
    lines: Sequence[Line] = ()


_SHOWN = [
    invoices.c[name]
    for name in ("id", "month", "status", "review_reason", "plan", "series_peak", "series_limit", "seats_limit")
] + [invoices.c[name] for name in ("currency", "total", "issued_at", "due_on")]


def _invoice(row: Row[tuple[object, ...]], lines: Sequence[Line] = ()) -> Invoice:
    values = dict(row._mapping)
    values["status"] = InvoiceStatus(values["status"])
    values["review_reason"] = None if values["review_reason"] is None else ReviewReason(values["review_reason"])
    return Invoice(**values, lines=lines)


async def get_terms(connection: AsyncConnection) -> Terms | None:
    row = (await connection.execute(select(*(terms_table.c[name] for name in _TERMS)))).first()
    return None if row is None else Terms(**row._mapping)


async def put_terms(connection: AsyncConnection, tenant_id: UUID, terms: Terms) -> None:
    values = {name: getattr(terms, name) for name in _TERMS}
    await connection.execute(
        insert(terms_table)
        .values(tenant_id=tenant_id, **values)
        .on_conflict_do_update(index_elements=["tenant_id"], set_={**values, "updated_at": func.now()})
    )


async def lock_invoices(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Hold the tenant's invoices and terms until the transaction ends: its months are made one by one."""
    key = func.hashtextextended(f"billing.invoices:{tenant_id}", 0)
    await connection.execute(select(func.pg_advisory_xact_lock(key)))


async def plan_states(connection: AsyncConnection, month: date) -> list[PlanState]:
    """The last change of plan before the month, and those of the month."""
    start = datetime.combine(month, time(0), tzinfo=UTC)
    end = datetime.combine(next_month(month), time(0), tzinfo=UTC)
    shown = [plan_changes.c[name] for name in ("changed_at", "plan", "active_series_limit", "planner_seats_limit")]
    before = select(*shown).where(plan_changes.c.changed_at < start).order_by(plan_changes.c.changed_at.desc()).limit(1)
    during = (
        select(*shown)
        .where(plan_changes.c.changed_at >= start, plan_changes.c.changed_at < end)
        .order_by(plan_changes.c.changed_at)
    )
    rows = [*await connection.execute(before), *await connection.execute(during)]
    return [PlanState(**row._mapping) for row in rows]


async def statuses(connection: AsyncConnection) -> dict[date, InvoiceStatus]:
    """The status of each month that has an invoice. A tenant has one a month."""
    rows = await connection.execute(select(invoices.c.month, invoices.c.status))
    return {row.month: InvoiceStatus(row.status) for row in rows}


async def of_month(connection: AsyncConnection, month: date) -> Invoice | None:
    """Without its lines."""
    row = (await connection.execute(select(*_SHOWN).where(invoices.c.month == month))).first()
    return None if row is None else _invoice(row)


async def put_invoice(
    connection: AsyncConnection, tenant_id: UUID, found: Calculation, *, issued_at: datetime, due_on: date
) -> Invoice:
    """Write the month's invoice, or what a held one became. The database refuses to touch an issued one."""
    issued = found.reason is None
    values = {
        "status": InvoiceStatus.ISSUED if issued else InvoiceStatus.NEEDS_REVIEW,
        "review_reason": found.reason,
        "plan": found.plan,
        "series_peak": found.series_peak,
        "series_limit": found.series_limit,
        "seats_limit": found.seats_limit,
        "total": found.total,
        "issued_at": issued_at if issued else None,
        "due_on": due_on if issued else None,
    }
    held = (await connection.execute(select(invoices.c.id).where(invoices.c.month == found.month))).scalar_one_or_none()
    invoice_id = uuid7() if held is None else held
    if held is None:
        await connection.execute(
            insert(invoices).values(tenant_id=tenant_id, id=invoice_id, month=found.month, **values)
        )
    else:
        await connection.execute(update(invoices).where(invoices.c.id == invoice_id).values(**values))
    if found.lines:
        await connection.execute(
            insert(invoice_lines),
            [
                {
                    "tenant_id": tenant_id,
                    "invoice_id": invoice_id,
                    "position": position,
                    "kind": line.kind,
                    "plan": line.plan,
                    "first_day": line.first_day,
                    "last_day": line.last_day,
                    "quantity": line.quantity,
                    "unit_price": line.unit_price,
                    "amount": line.amount,
                }
                for position, line in enumerate(found.lines, start=1)
            ],
        )
    row = (await connection.execute(select(*_SHOWN).where(invoices.c.id == invoice_id))).one()
    return _invoice(row, found.lines)


async def get_invoice(connection: AsyncConnection, invoice_id: UUID) -> Invoice | None:
    row = (await connection.execute(select(*_SHOWN).where(invoices.c.id == invoice_id))).first()
    if row is None:
        return None
    shown = [invoice_lines.c[name] for name in ("kind", "plan", "first_day", "last_day", "quantity", "unit_price")]
    query = (
        select(*shown, invoice_lines.c.amount)
        .where(invoice_lines.c.invoice_id == invoice_id)
        .order_by(invoice_lines.c.position)
    )
    lines = [Line(**{**each._mapping, "kind": LineKind(each.kind)}) for each in await connection.execute(query)]
    return _invoice(row, lines)


async def list_invoices(connection: AsyncConnection, page: PageParams) -> tuple[list[Invoice], str | None]:
    """The newest month first, without their lines."""
    rows, cursor = await paginate(
        connection, select(*_SHOWN), [invoices.c.month], page, query_id=query_digest("invoices"), descending=True
    )
    return [_invoice(row) for row in rows], cursor
