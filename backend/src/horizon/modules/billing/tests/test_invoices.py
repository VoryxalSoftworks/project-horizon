"""What a month costs (issue #572, pricing-and-packaging §3 and §7): the rules, without a database."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from horizon.modules.billing.domain.invoices import (
    UNKNOWN_PLAN,
    Calculation,
    LineKind,
    PlanState,
    ReviewReason,
    calculate,
    months_to_invoice,
    next_invoice_start,
)
from horizon.modules.billing.domain.prices import LIST_PRICES, InvalidTerms, Terms, centavos, check_terms, reais
from horizon.modules.billing.domain.usage import PLANS

APRIL = date(2027, 4, 1)  # 30 days
BEFORE = datetime(2027, 1, 10, 12, tzinfo=UTC)
TERMS = Terms(first_month=APRIL)


def in_april(day: int, hour: int = 12) -> datetime:
    return datetime(2027, 4, day, hour, tzinfo=UTC)


def lines(found: Calculation) -> list[tuple[LineKind, str, int, int, int]]:
    """Kind, plan, quantity, unit price and amount."""
    return [(line.kind, line.plan, line.quantity, line.unit_price, line.amount) for line in found.lines]


def test_the_fee_and_the_extra_blocks_of_the_peak() -> None:
    on_essencial = [PlanState(BEFORE, "essencial")]

    within = calculate(APRIL, on_essencial, 5_000, TERMS)
    one_more = calculate(APRIL, on_essencial, 5_001, TERMS)
    three_blocks = calculate(APRIL, on_essencial, 7_001, TERMS)
    profissional = calculate(APRIL, [PlanState(BEFORE, "profissional")], 51_000, TERMS)

    assert lines(within) == [(LineKind.PLAN_FEE, "essencial", 1, 490_000, 490_000)]
    assert (within.reason, within.total) == (None, 490_000)
    assert lines(one_more)[1:] == [(LineKind.EXTRA_SERIES, "essencial", 1, 60_000, 60_000)]  # a started block, whole
    assert three_blocks.total == 490_000 + 3 * 60_000
    assert profissional.total == 1_490_000 + 25_000
    assert (one_more.series_peak, one_more.series_limit) == (5_001, 5_000)


def test_a_month_whose_plan_is_not_known_from_its_start_is_held() -> None:
    kept = [PlanState(BEFORE, UNKNOWN_PLAN), PlanState(in_april(16), "profissional")]
    assert calculate(APRIL, kept, 10, TERMS) == Calculation(APRIL, ReviewReason.PLAN_MISSING, series_peak=10)
    since_the_first = [kept[0], PlanState(in_april(1), "profissional")]
    assert calculate(APRIL, since_the_first, 10, TERMS).total == 1_490_000


def test_only_seats_sold_are_charged() -> None:
    priced = Terms(first_month=APRIL, extra_seat=9_000)
    five_seats = [PlanState(BEFORE, "essencial", planner_seats_limit=5)]  # three of the plan and two sold

    assert calculate(APRIL, [PlanState(BEFORE, "essencial")], 10, priced).total == 490_000
    assert lines(calculate(APRIL, five_seats, 10, priced))[1:] == [
        (LineKind.EXTRA_SEATS, "essencial", 2, 9_000, 18_000)
    ]
    fewer = [PlanState(BEFORE, "essencial", planner_seats_limit=2)]
    assert calculate(APRIL, fewer, 10, priced).total == 490_000  # fewer than the plan's take nothing off


def test_an_upgrade_is_charged_by_day() -> None:
    found = calculate(APRIL, [PlanState(BEFORE, "essencial"), PlanState(in_april(16), "profissional")], 20_000, TERMS)

    assert [(line.first_day.day, line.last_day.day, line.amount) for line in found.lines] == [
        (1, 15, 245_000),
        (16, 30, 745_000),
    ]
    assert found.total == 990_000
    assert found.series_limit == 50_000  # the month's larger limit: no extra block
    assert found.plan == "profissional"


def test_seats_sold_in_the_month_are_charged_by_day() -> None:
    priced = Terms(first_month=APRIL, extra_seat=9_000)
    sold = [PlanState(BEFORE, "essencial"), PlanState(in_april(21), "essencial", planner_seats_limit=5)]

    found = calculate(APRIL, sold, 10, priced)

    assert found.lines[0].amount == 490_000  # the fee is one line: the plan is the same
    assert [(line.quantity, line.first_day.day, line.amount) for line in found.lines[1:]] == [(2, 21, 6_000)]


def test_a_downgrade_counts_from_the_next_month() -> None:
    down = [PlanState(BEFORE, "profissional"), PlanState(in_april(5), "essencial")]

    april = calculate(APRIL, down, 20_000, TERMS)
    may = calculate(date(2027, 5, 1), down, 5_000, TERMS)

    assert lines(april) == [(LineKind.PLAN_FEE, "profissional", 1, 1_490_000, 1_490_000)]
    assert lines(may) == [(LineKind.PLAN_FEE, "essencial", 1, 490_000, 490_000)]


def test_an_upgrade_after_a_downgrade_of_the_month_charges_the_larger_plan_once() -> None:
    changes = [
        PlanState(BEFORE, "profissional"),
        PlanState(in_april(5), "essencial"),
        PlanState(in_april(20), "profissional"),
    ]
    assert calculate(APRIL, changes, 10, TERMS).total == 1_490_000


def test_a_change_put_right_on_the_same_day_charges_nothing() -> None:
    mistyped = [
        PlanState(BEFORE, "essencial"),
        PlanState(in_april(9, 14), "enterprise", active_series_limit=400_000),
        PlanState(in_april(9, 15), "essencial"),
    ]
    found = calculate(APRIL, mistyped, 5_500, TERMS)
    assert (found.total, found.series_limit) == (550_000, 5_000)


def test_the_first_plan_is_charged_from_its_day() -> None:
    found = calculate(APRIL, [PlanState(in_april(16), "essencial")], 10, TERMS)
    assert found.total == 245_000


def test_parts_of_a_month_are_rounded_to_the_centavo() -> None:
    priced = Terms(first_month=APRIL, negotiated_plan="enterprise", monthly_fee=1_000_001, extra_block=100)
    found = calculate(APRIL, [PlanState(in_april(24), "enterprise")], 10, priced)
    assert found.total == 233_334  # 7 days of 30: 233,333.57


def test_a_price_that_is_missing_holds_the_month() -> None:
    enterprise = [PlanState(BEFORE, "enterprise")]
    negotiated = Terms(first_month=APRIL, negotiated_plan="enterprise", monthly_fee=3_500_000)

    assert calculate(APRIL, enterprise, 10, TERMS).reason is ReviewReason.PLAN_PRICE_MISSING
    assert calculate(APRIL, enterprise, 250_000, negotiated).total == 3_500_000
    assert calculate(APRIL, enterprise, 250_001, negotiated).reason is ReviewReason.SERIES_PRICE_MISSING
    seats = [PlanState(BEFORE, "essencial", planner_seats_limit=4)]
    held = calculate(APRIL, seats, 10, TERMS)
    assert held.reason is ReviewReason.SEAT_PRICE_MISSING
    assert (held.total, held.lines) == (None, ())  # nothing is guessed
    unknown = [PlanState(BEFORE, "trial")]  # a plan that billing has no price for
    assert calculate(APRIL, unknown, 10, TERMS).reason is ReviewReason.PLAN_PRICE_MISSING


def test_a_month_without_a_count_or_a_plan_is_held() -> None:
    assert calculate(APRIL, [PlanState(BEFORE, "essencial")], None, TERMS).reason is ReviewReason.USAGE_NOT_COUNTED
    assert calculate(APRIL, [], 10, TERMS).reason is ReviewReason.PLAN_MISSING


def test_a_negotiated_price_is_of_the_plan_it_names() -> None:
    terms = Terms(first_month=APRIL, negotiated_plan="essencial", monthly_fee=400_000)
    change = [PlanState(BEFORE, "essencial"), PlanState(in_april(16), "profissional")]

    assert calculate(APRIL, change[:1], 5_001, terms).total == 400_000 + 60_000  # the block's price is the list's
    assert calculate(APRIL, change, 10, terms).total == 200_000 + 745_000


def test_every_plan_has_an_entry_in_the_price_list() -> None:
    assert list(LIST_PRICES) == ["essencial", "profissional", "enterprise"]  # the smallest first: what an upgrade is
    assert set(LIST_PRICES) == set(PLANS)


def test_a_finished_month_is_invoiced_once_its_last_day_is_counted() -> None:
    terms = Terms(first_month=date(2027, 2, 1))
    february_and_march = [date(2027, 2, 1), date(2027, 3, 1)]

    assert months_to_invoice(terms, datetime(2027, 4, 1, 9, tzinfo=UTC)) == february_and_march
    assert months_to_invoice(terms, datetime(2027, 4, 1, 8, 59, tzinfo=UTC)) == february_and_march[:1]
    assert months_to_invoice(terms, datetime(2027, 2, 20, tzinfo=UTC)) == []


def test_the_last_month_is_invoiced_before_it_ends_and_none_after_it() -> None:
    terms = Terms(first_month=date(2027, 2, 1), last_month=date(2027, 3, 1))

    assert months_to_invoice(terms, datetime(2027, 3, 10, tzinfo=UTC)) == [date(2027, 2, 1), date(2027, 3, 1)]
    assert months_to_invoice(terms, datetime(2027, 6, 10, tzinfo=UTC)) == [date(2027, 2, 1), date(2027, 3, 1)]
    assert months_to_invoice(terms, datetime(2027, 2, 10, tzinfo=UTC)) == []


def test_the_next_start_is_the_first_of_a_month_at_nine() -> None:
    first = datetime(2027, 5, 1, 9, tzinfo=UTC)
    assert next_invoice_start(datetime(2027, 4, 12, tzinfo=UTC)) == first
    assert next_invoice_start(datetime(2027, 5, 1, 8, tzinfo=UTC)) == first
    assert next_invoice_start(first) == datetime(2027, 6, 1, 9, tzinfo=UTC)


def test_amounts_are_whole_centavos() -> None:
    assert (centavos("4900.00"), centavos("4900"), centavos("0.60")) == (490_000, 490_000, 60)
    assert (reais(490_000), reais(5)) == ("4900.00", "0.05")
    for wrong in ("4.900,00", "1.5", "-3.00", "1e3", ""):
        with pytest.raises(ValueError, match="like 4900.00"):
            centavos(wrong)


@pytest.mark.parametrize(
    "terms",
    [
        Terms(first_month=date(2027, 4, 2)),
        Terms(first_month=APRIL, payment_days=0),
        Terms(first_month=APRIL, payment_days=91),
        Terms(first_month=APRIL, monthly_fee=1),
        Terms(first_month=APRIL, negotiated_plan="essencial"),
        Terms(first_month=APRIL, negotiated_plan="platinum", monthly_fee=1),
        Terms(first_month=APRIL, last_month=date(2027, 3, 1)),
    ],
)
def test_terms_that_make_no_sense_are_refused(terms: Terms) -> None:
    with pytest.raises(InvalidTerms):
        check_terms(terms)
