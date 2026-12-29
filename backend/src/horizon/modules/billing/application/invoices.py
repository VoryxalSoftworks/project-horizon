"""A tenant's billing terms and its monthly invoices (issue #572, pricing-and-packaging §7).

The monthly job (`billing.workflows.monthly_invoice`) makes the invoices with `make_invoices`. Nothing is sent or
charged here. Terms and invoices are audited without an amount of an invoice.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.core.http.pagination import PageParams
from horizon.core.schedules import put_due
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit import api as audit
from horizon.modules.billing.domain.invoices import (
    INVOICE_ITEM,
    INVOICE_KIND,
    MAX_MONTHS,
    InvoiceNotFound,
    InvoiceStatus,
    calculate,
    months_to_invoice,
    next_invoice_start,
)
from horizon.modules.billing.domain.prices import InvalidTerms, Terms, check_terms
from horizon.modules.billing.domain.usage import Meter, month_start, monthly_peak, next_month
from horizon.modules.billing.infrastructure import invoice_tables, usage_tables
from horizon.modules.billing.infrastructure.invoice_tables import Invoice

logger = logging.getLogger("horizon.billing")

TERMS = "billing_terms"  # audit target types
INVOICE = "invoice"


@dataclass(frozen=True, slots=True)
class Made:
    issued: int
    held: int  # months that need a person, those held before included


async def set_terms(
    unit_of_work: UnitOfWork,
    context: TenantContext,
    terms: Terms,
    *,
    actor: audit.Actor,
    now: datetime,
    clear_last_month: bool = False,
) -> datetime:
    """Record what was agreed with the tenant, in place of what was recorded, and make its monthly job due: now when an
    invoice is held, which these terms may release, and otherwise at the next start, so that a mistake can still be put
    right. Returns when. Invoices already issued keep the prices they had, and a customer who leaves keeps the recorded
    last month, unless `clear_last_month`."""
    async with unit_of_work.transaction(context) as connection:
        await invoice_tables.lock_invoices(connection, context.tenant_id)
        recorded = await invoice_tables.get_terms(connection)
        if terms.last_month is None and recorded is not None and not clear_last_month:
            terms = replace(terms, last_month=recorded.last_month)
        check_terms(terms)
        await invoice_tables.put_terms(connection, context.tenant_id, terms)
        held = InvoiceStatus.NEEDS_REVIEW in (await invoice_tables.statuses(connection)).values()
        due = now if held else next_invoice_start(now)
        await put_due(connection, context.tenant_id, INVOICE_KIND, INVOICE_ITEM, due)
        await _record_terms(connection, context, terms, actor)
    return due


async def end_billing(
    unit_of_work: UnitOfWork, context: TenantContext, last_month: date, *, actor: audit.Actor, now: datetime
) -> None:
    """Record the last month to invoice of a customer who leaves: the current one at the latest. It is charged whole,
    like a month with a smaller plan. The monthly job makes it without waiting for its end."""
    async with unit_of_work.transaction(context) as connection:
        await invoice_tables.lock_invoices(connection, context.tenant_id)
        terms = await invoice_tables.get_terms(connection)
        if terms is None:
            raise InvalidTerms("the tenant has no billing terms: it is not invoiced, and there is no last invoice")
        if last_month > month_start(now.astimezone(UTC).date()):
            raise InvalidTerms("the last month has not begun: run this in that month")
        after = [month for month in await invoice_tables.statuses(connection) if month > last_month]
        if after:
            raise InvalidTerms(f"a later month was invoiced: {max(after):%Y-%m}")
        ended = replace(terms, last_month=last_month)
        check_terms(ended)
        if ended == terms:
            return
        await invoice_tables.put_terms(connection, context.tenant_id, ended)
        await _record_terms(connection, context, ended, actor)


async def _record_terms(connection: AsyncConnection, context: TenantContext, terms: Terms, actor: audit.Actor) -> None:
    details: dict[str, str | int | None] = {
        "first_month": terms.first_month.isoformat(),
        "last_month": None if terms.last_month is None else terms.last_month.isoformat(),
        "payment_days": terms.payment_days,
        "negotiated_plan": terms.negotiated_plan,
        "monthly_fee_centavos": terms.monthly_fee,
        "extra_block_centavos": terms.extra_block,
        "extra_seat_centavos": terms.extra_seat,
    }
    target = (TERMS, str(context.tenant_id))
    await audit.record(connection, context.tenant_id, actor, "billing_terms.changed", target=target, details=details)


async def make_invoices(
    unit_of_work: UnitOfWork, context: TenantContext, *, clock: datetime, actor: audit.Actor
) -> Made:
    """Invoice each month that may be and has no invoice, the oldest first, and look again at those that are held.
    `MAX_MONTHS` of each at most. Each month is a transaction, so a repeat goes on where the last one stopped."""
    async with unit_of_work.transaction(context) as connection:
        terms = await invoice_tables.get_terms(connection)
        known = await invoice_tables.statuses(connection)
    months = [] if terms is None else months_to_invoice(terms, clock)
    missing = [month for month in months if month not in known]
    held = [month for month in months if known.get(month) is InvoiceStatus.NEEDS_REVIEW]
    made = [
        await _invoice_month(unit_of_work, context, month, clock=clock, actor=actor)
        for month in [*missing[:MAX_MONTHS], *held[-MAX_MONTHS:]]
    ]
    issued = sum(status is InvoiceStatus.ISSUED for status in made)
    return Made(issued=issued, held=sum(status is InvoiceStatus.NEEDS_REVIEW for status in made))


async def _invoice_month(
    unit_of_work: UnitOfWork, context: TenantContext, month: date, *, clock: datetime, actor: audit.Actor
) -> InvoiceStatus | None:
    """None when the terms changed meanwhile and leave the month out."""
    async with unit_of_work.transaction(context) as connection:
        await invoice_tables.lock_invoices(connection, context.tenant_id)
        before = await invoice_tables.of_month(connection, month)
        if before is not None and before.status is InvoiceStatus.ISSUED:
            return before.status  # another run made it meanwhile
        terms = await invoice_tables.get_terms(connection)
        if terms is None or month not in months_to_invoice(terms, clock):
            return None
        states = await invoice_tables.plan_states(connection, month)
        days = await usage_tables.days_of(connection, Meter.ACTIVE_SERIES, month, next_month(month))
        found = calculate(month, states, monthly_peak(quantity for _, quantity in days), terms)
        due_on = clock.astimezone(UTC).date() + timedelta(days=terms.payment_days)
        invoice = await invoice_tables.put_invoice(connection, context.tenant_id, found, issued_at=clock, due_on=due_on)
        if before is not None and before.review_reason is invoice.review_reason:
            return invoice.status  # still held, for the same reason: said before
        issued = invoice.status is InvoiceStatus.ISSUED
        details: dict[str, str | int | None] = {"month": f"{month:%Y-%m}", "reason": invoice.review_reason}
        await audit.record(
            connection,
            context.tenant_id,
            actor,
            "invoice.issued" if issued else "invoice.held",
            target=(INVOICE, invoice.id),
            details=details,
        )
    if not issued:
        logger.warning("an invoice needs review", extra={"month": f"{month:%Y-%m}", "reason": invoice.review_reason})
    return invoice.status


async def list_invoices(
    unit_of_work: UnitOfWork, context: TenantContext, page: PageParams
) -> tuple[Sequence[Invoice], str | None]:
    async with unit_of_work.transaction(context) as connection:
        return await invoice_tables.list_invoices(connection, page)


async def get_invoice(unit_of_work: UnitOfWork, context: TenantContext, invoice_id: UUID) -> Invoice:
    async with unit_of_work.transaction(context) as connection:
        found = await invoice_tables.get_invoice(connection, invoice_id)
    if found is None:
        raise InvoiceNotFound("no such invoice")
    return found


async def invoice_of(unit_of_work: UnitOfWork, context: TenantContext, month: date) -> Invoice | None:
    """The month's invoice without its lines, if it has one."""
    async with unit_of_work.transaction(context) as connection:
        return await invoice_tables.of_month(connection, month)
