from datetime import date, timedelta

from horizon.synthetic.periods import ANCHOR, black_friday, build_calendar, easter, national_holidays


def test_easter_matches_known_dates() -> None:
    assert easter(2024) == date(2024, 3, 31)
    assert easter(2025) == date(2025, 4, 20)
    assert easter(2026) == date(2026, 4, 5)


def test_national_holidays_include_the_easter_based_ones() -> None:
    holidays = national_holidays(2025)
    carnival = {date(2025, 3, 3), date(2025, 3, 4)}
    assert carnival | {date(2025, 4, 18), date(2025, 6, 19)} <= holidays  # Good Friday, Corpus Christi
    assert {date(2025, 1, 1), date(2025, 4, 21), date(2025, 9, 7), date(2025, 12, 25)} <= holidays


def test_consciencia_negra_is_national_from_2024() -> None:
    assert date(2024, 11, 20) in national_holidays(2024)
    assert date(2023, 11, 20) not in national_holidays(2023)


def test_black_friday_follows_the_fourth_thursday_of_november() -> None:
    assert black_friday(2024) == date(2024, 11, 29)  # November starts on a Friday: not the 4th Friday
    assert black_friday(2019) == date(2019, 11, 29)
    assert black_friday(2025) == date(2025, 11, 28)
    assert black_friday(2026) == date(2026, 11, 27)


def test_weekly_calendar_ends_before_the_anchor() -> None:
    calendar = build_calendar("week", 2)
    assert len(calendar.starts) == 104
    assert all(start.weekday() == 0 for start in calendar.starts)
    assert calendar.starts[-1] == ANCHOR - timedelta(weeks=1)
    christmas_week = next(i for i, s in enumerate(calendar.starts) if s <= date(2025, 12, 25) < s + timedelta(7))
    assert calendar.holiday_days[christmas_week] >= 1
    assert int(calendar.black_friday.sum()) == 2  # 2024 and 2025


def test_monthly_calendar_counts_working_days() -> None:
    calendar = build_calendar("month", 2)
    assert calendar.starts[0] == date(2024, 11, 1) and calendar.starts[-1] == date(2026, 10, 1)
    assert all(start.day == 1 for start in calendar.starts)
    march_2025 = calendar.starts.index(date(2025, 3, 1))
    assert calendar.working_days[march_2025] == 21
    assert calendar.holiday_days[march_2025] == 2  # Carnival Monday and Tuesday


def test_until_moves_the_history_with_its_holidays() -> None:
    until = date(2027, 3, 1)
    calendar = build_calendar("week", 3, until)
    assert len(calendar.starts) == 156
    assert calendar.starts[-1] == until - timedelta(weeks=1)
    for week, start in enumerate(calendar.starts):  # each holiday stays on its own date, not on its place in the series
        weekdays = [start + timedelta(days=day) for day in range(5)]
        assert calendar.holiday_days[week] == sum(day in national_holidays(day.year) for day in weekdays)
    fridays = {black_friday(year) for year in (2024, 2025, 2026)}
    marked = [s for s, black in zip(calendar.starts, calendar.black_friday, strict=True) if black]
    assert [s <= f < s + timedelta(7) for s, f in zip(marked, sorted(fridays), strict=True)] == [True] * 3


def test_until_leaves_out_its_own_month() -> None:
    assert build_calendar("month", 1, date(2027, 3, 1)).starts[-1] == date(2027, 2, 1)
