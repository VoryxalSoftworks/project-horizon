"""The rules of a tenant event, without a database."""

from datetime import date

import pytest

from horizon.ml.calendar.features import EVENT_KINDS
from horizon.modules.forecasting.domain.errors import InvalidEvent
from horizon.modules.forecasting.domain.events import MAX_DAYS, MAX_LOCATIONS, MAX_NAME, EventKind, check_event

DAY = date(2026, 11, 23)


def test_the_kinds_are_the_calendar_s() -> None:
    assert tuple(kind.value for kind in EventKind) == EVENT_KINDS


def test_an_event_within_the_rules_passes() -> None:
    check_event("Black Friday", DAY, DAY, ())
    check_event("x" * MAX_NAME, DAY, date.fromordinal(DAY.toordinal() + MAX_DAYS - 1), ("L1", "L2"))


@pytest.mark.parametrize(
    ("name", "last", "codes"),
    [
        ("", DAY, ()),
        ("   ", DAY, ()),
        ("x" * (MAX_NAME + 1), DAY, ()),
        ("a\x00b", DAY, ()),
        ("ok", date(2026, 11, 22), ()),
        ("ok", date.fromordinal(DAY.toordinal() + MAX_DAYS), ()),
        ("ok", DAY, ("L1", "L1")),
        ("ok", DAY, (" L1",)),
        ("ok", DAY, ("",)),
        ("ok", DAY, tuple(f"L{n}" for n in range(MAX_LOCATIONS + 1))),
    ],
)
def test_an_event_that_breaks_a_rule_is_refused_without_its_values(
    name: str, last: date, codes: tuple[str, ...]
) -> None:
    with pytest.raises(InvalidEvent) as refused:
        check_event(name, DAY, last, codes)
    assert "L1" not in str(refused.value) and (not name.strip() or name not in str(refused.value))
