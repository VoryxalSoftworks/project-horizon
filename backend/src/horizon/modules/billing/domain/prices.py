"""What a month costs: the price list and a tenant's billing terms (pricing-and-packaging §3 and §7, issue #572).

Every amount is in whole centavos of BRL. The list is the hypothesis of pricing §3: it bills nobody until an operator
records a tenant's terms (`admin set-billing-terms`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from horizon.modules.billing.domain.errors import BillingError

CURRENCY = "BRL"
SERIES_BLOCK = 1_000  # active series above the limit are sold in blocks; one that is started is charged whole
PAYMENT_DAYS = 15
MAX_PAYMENT_DAYS = 90

_REAIS = re.compile(r"([0-9]{1,9})(?:\.([0-9]{2}))?")


@dataclass(frozen=True, slots=True)
class PlanPrice:
    monthly_fee: int | None  # None: only the tenant's terms can say
    extra_block: int | None  # per started block of `SERIES_BLOCK` active series


# The smallest plan first: a change to a later one is an upgrade.
LIST_PRICES: Mapping[str, PlanPrice] = {
    "essencial": PlanPrice(monthly_fee=490_000, extra_block=60_000),
    "profissional": PlanPrice(monthly_fee=1_490_000, extra_block=25_000),
    "enterprise": PlanPrice(monthly_fee=None, extra_block=None),
}


class InvalidTerms(BillingError):
    code = "invalid_billing_terms"
    status = 422
    title = "Invalid billing terms"


@dataclass(frozen=True, slots=True)
class Terms:
    """What was agreed with a tenant. One without terms is never invoiced."""

    first_month: date  # the first one invoiced
    payment_days: int = PAYMENT_DAYS  # from the invoice to its due date
    negotiated_plan: str | None = None  # the plan that `monthly_fee` and `extra_block` are of
    monthly_fee: int | None = None  # None: the list's
    extra_block: int | None = None  # None: the list's
    extra_seat: int | None = None  # a month of a planner seat beyond the plan's, on any plan; the list has no price
    last_month: date | None = None  # of a customer who leaves: none after it is invoiced

    def price(self, plan: str) -> PlanPrice:
        listed = LIST_PRICES.get(plan, PlanPrice(None, None))
        if plan != self.negotiated_plan:
            return listed
        return PlanPrice(
            listed.monthly_fee if self.monthly_fee is None else self.monthly_fee,
            listed.extra_block if self.extra_block is None else self.extra_block,
        )


def check_terms(terms: Terms) -> None:
    if any(month is not None and month.day != 1 for month in (terms.first_month, terms.last_month)):
        raise InvalidTerms("a month is named by its first day")
    if terms.last_month is not None and terms.last_month < terms.first_month:
        raise InvalidTerms("the last month is not before the first one")
    if not 1 <= terms.payment_days <= MAX_PAYMENT_DAYS:
        raise InvalidTerms(f"an invoice is due in 1 to {MAX_PAYMENT_DAYS} days")
    if terms.negotiated_plan is not None and terms.negotiated_plan not in LIST_PRICES:
        raise InvalidTerms(f"a plan is one of {list(LIST_PRICES)}")
    if (terms.negotiated_plan is None) != (terms.monthly_fee is None and terms.extra_block is None):
        raise InvalidTerms("a negotiated fee or block price names the plan it is of, and a plan needs one of them")


def centavos(text: str) -> int:
    """An amount in reais, such as `4900.00`, in centavos."""
    found = _REAIS.fullmatch(text)
    if found is None:
        raise ValueError("an amount in reais is written like 4900.00")
    return int(found[1]) * 100 + int(found[2] or 0)


def reais(amount: int) -> str:
    return f"{amount // 100}.{amount % 100:02d}"
