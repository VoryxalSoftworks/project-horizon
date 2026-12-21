"""The calendar of a location: national, state and municipal holidays, optional days and commercial dates."""

from datetime import date

import pytest

from horizon.core.canonical.contracts import STATE_CODES
from horizon.ml.calendar import (
    COMMERCIAL_DATES,
    MUNICIPAL,
    VERSION,
    Holiday,
    Place,
    commercial_dates,
    holidays,
)

SAO_PAULO, RIO = "3550308", "3304557"


def days(place: Place, year: int, kind: str) -> set[date]:
    return {holiday.day for holiday in holidays(place, year, year) if holiday.kind == kind}


def test_the_national_holidays_of_a_year() -> None:
    assert days(Place(), 2026, "national") == {
        date(2026, 1, 1), date(2026, 4, 3), date(2026, 4, 21), date(2026, 5, 1), date(2026, 9, 7),
        date(2026, 10, 12), date(2026, 11, 2), date(2026, 11, 15), date(2026, 11, 20), date(2026, 12, 25),
    }  # fmt: skip


def test_consciencia_negra_is_national_from_2024() -> None:
    assert date(2023, 11, 20) not in days(Place(), 2023, "national")
    assert date(2024, 11, 20) in days(Place(), 2024, "national")


@pytest.mark.parametrize(
    ("year", "good_friday", "carnival_tuesday", "corpus_christi"),
    [
        (1990, date(1990, 4, 13), date(1990, 2, 27), date(1990, 6, 14)),
        (2026, date(2026, 4, 3), date(2026, 2, 17), date(2026, 6, 4)),
        (2100, date(2100, 3, 26), date(2100, 2, 9), date(2100, 5, 27)),
    ],
)
def test_the_moveable_days_follow_easter(
    year: int, good_friday: date, carnival_tuesday: date, corpus_christi: date
) -> None:
    assert good_friday in days(Place(), year, "national")
    assert {carnival_tuesday, corpus_christi} <= days(Place(), year, "optional")


@pytest.mark.parametrize(
    ("state", "day"),
    [("SP", date(2026, 7, 9)), ("RS", date(2026, 9, 20)), ("BA", date(2026, 7, 2)), ("RJ", date(2026, 4, 23))],
)
def test_a_state_holiday_reaches_that_state_only(state: str, day: date) -> None:
    assert day in days(Place(state), 2026, "state")
    other = "MG" if state != "MG" else "SP"
    assert day not in {holiday.day for holiday in holidays(Place(other), 2026, 2026)}


def test_every_state_has_a_calendar() -> None:
    for state in STATE_CODES:
        assert days(Place(state), 2026, "national") == days(Place(), 2026, "national")


def test_a_capital_s_municipal_holiday_reaches_that_municipality_only() -> None:
    assert date(2026, 1, 25) in days(Place(municipality_code=SAO_PAULO), 2026, "municipal")
    assert date(2026, 1, 25) not in {h.day for h in holidays(Place("SP"), 2026, 2026)}
    assert date(2026, 1, 20) in days(Place(municipality_code=RIO), 2026, "municipal")
    assert date(2026, 1, 20) not in {h.day for h in holidays(Place(municipality_code=SAO_PAULO), 2026, 2026)}


def test_the_municipality_names_the_state() -> None:
    assert Place(municipality_code=SAO_PAULO).state == "SP"
    assert date(2026, 7, 9) in days(Place(municipality_code=SAO_PAULO), 2026, "state")


@pytest.mark.parametrize(
    ("state", "municipality"), [("XX", None), (None, "355030"), (None, "9550308"), ("RJ", SAO_PAULO)]
)
def test_an_unknown_state_or_municipality_is_refused(state: str | None, municipality: str | None) -> None:
    with pytest.raises(ValueError, match=r"state|municipality") as refused:
        Place(state, municipality)
    assert "XX" not in str(refused.value)  # the value is the tenant's data


def test_a_day_counts_once_as_its_first_kind() -> None:
    # 20/11 was a state holiday in some states before it became national; from 2024 it is national only.
    found = [holiday for holiday in holidays(Place("AM"), 2024, 2024) if holiday.day == date(2024, 11, 20)]
    assert [holiday.kind for holiday in found] == ["national"]


def test_holidays_are_in_date_order_across_years() -> None:
    found = holidays(Place(municipality_code=SAO_PAULO), 2025, 2027)
    assert [holiday.day for holiday in found] == sorted({holiday.day for holiday in found})
    assert all(isinstance(holiday, Holiday) and holiday.name for holiday in found)


def test_years_outside_the_calendar_are_refused() -> None:
    with pytest.raises(ValueError, match="years"):
        holidays(Place(), 1949, 2026)
    with pytest.raises(ValueError, match="years"):
        holidays(Place(), 2027, 2026)


def test_the_municipal_file_covers_the_capitals_with_sources() -> None:
    capitals = {
        "1100205", "1200401", "1302603", "1400100", "1501402", "1600303", "1721000", "2111300", "2211001",
        "2304400", "2408102", "2507507", "2611606", "2704302", "2800308", "2927408", "3106200", "3205309",
        "3304557", "3550308", "4106902", "4205407", "4314902", "5002704", "5103403", "5208707",
    }  # fmt: skip
    # Brasília's holidays are the Federal District's; Fortaleza's one fixed date is already a state holiday of Ceará.
    assert set(MUNICIPAL) == capitals - {"2304400"}
    fortaleza = holidays(Place(municipality_code="2304400"), 2027, 2027)
    assert (date(2027, 8, 15), "state") in {(h.day, h.kind) for h in fortaleza}
    for code in capitals:  # each code's IBGE check digit
        digits = [int(c) for c in code]
        total = sum(sum(divmod(d * w, 10)) for d, w in zip(digits[:6], (1, 2, 1, 2, 1, 2), strict=True))
        assert (10 - total % 10) % 10 == digits[6], code


@pytest.mark.parametrize(
    ("name", "day"),
    [
        ("mothers_day", date(2026, 5, 10)),
        ("valentines_day", date(2026, 6, 12)),
        ("fathers_day", date(2026, 8, 9)),
        ("childrens_day", date(2026, 10, 12)),
        ("black_friday", date(2026, 11, 27)),
        ("christmas", date(2026, 12, 25)),
    ],
)
def test_the_commercial_dates(name: str, day: date) -> None:
    assert commercial_dates(name, 2026, 2026) == (day,)


def test_black_friday_follows_the_fourth_thursday() -> None:
    assert commercial_dates("black_friday", 2024, 2027) == (
        date(2024, 11, 29), date(2025, 11, 28), date(2026, 11, 27), date(2027, 11, 26),
    )  # fmt: skip
    assert set(COMMERCIAL_DATES) == {
        "mothers_day", "valentines_day", "fathers_day", "childrens_day", "black_friday", "christmas"
    }  # fmt: skip


def test_the_version_names_the_rules_and_the_file() -> None:
    assert VERSION.startswith("holidays ") and "municipal " in VERSION
