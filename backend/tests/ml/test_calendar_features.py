"""Calendar features per location and period: one function for the backtest and the forecast."""

from datetime import UTC, date, datetime, timedelta

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pytest

from horizon.ml.calendar import Place
from horizon.ml.calendar.ahead import known_ahead
from horizon.ml.calendar.explained import explained
from horizon.ml.calendar.features import EVENT_KINDS, MAX_WEEKS, Event, calendar_features, feature_names
from horizon.ml.panel import Panel, complete_periods

AS_OF = date(2026, 12, 14)
KNOWN_BY = datetime(2026, 12, 14, 10, tzinfo=UTC)  # a run registered on its as-of date
WEEKS = complete_periods("week", AS_OF, 60)
EARLY = datetime(2026, 1, 1, tzinfo=UTC)


def row(table: pa.Table, location: str | None, period: date) -> dict[str, int]:
    where = pc.equal(table["period"], pa.scalar(period, pa.date32()))
    found = table.filter(
        pc.and_(
            where,
            pc.is_null(table["location_code"]) if location is None else pc.equal(table["location_code"], location),
        )
    )
    assert found.num_rows == 1
    return {name: found[name][0].as_py() for name in feature_names()}


def features(events: list[Event] | None = None, **kwargs: object) -> pa.Table:
    places = {"SP1": Place(municipality_code="3550308"), "RS1": Place("RS"), "XX1": Place(), None: Place()}
    return calendar_features(WEEKS, "week", places, events or [], known_by=KNOWN_BY, **kwargs)  # type: ignore[arg-type]


def test_one_row_per_location_and_period() -> None:
    table = features()
    assert table.num_rows == 4 * WEEKS.size
    assert table.column_names == ["location_code", "period", *feature_names()]


def test_working_days_leave_out_the_location_s_holidays() -> None:
    table = features()
    # The week of 20/11/2026: Friday is national.
    assert row(table, "SP1", date(2026, 11, 16))["working_days"] == 4
    assert row(table, "SP1", date(2026, 11, 16))["holidays_national"] == 1
    # The week of 20/09/2026 (Sunday): Revolução Farroupilha in RS, a Sunday, so no working day lost.
    assert row(table, "RS1", date(2026, 9, 14))["holidays_state"] == 1
    assert row(table, "XX1", date(2026, 9, 14))["holidays_state"] == 0
    # 09/07/2026, Thursday: São Paulo state; Carnaval is optional and does not change working days.
    assert row(table, "SP1", date(2026, 7, 6))["working_days"] == 4
    carnival = row(table, "SP1", date(2026, 2, 16))
    assert (carnival["holidays_optional"], carnival["working_days"]) == (3, 5)


def test_a_municipal_holiday_reaches_its_municipality() -> None:
    table = features()
    assert row(table, "SP1", date(2026, 1, 19))["holidays_municipal"] == 1
    assert row(table, "RS1", date(2026, 1, 19))["holidays_municipal"] == 0


def test_weeks_to_and_from_a_commercial_date() -> None:
    table = features()
    assert row(table, None, date(2026, 11, 23))["black_friday_in_period"] == 1
    assert row(table, None, date(2026, 11, 16))["black_friday_weeks_to"] == 0  # the week before
    assert row(table, None, date(2026, 11, 2))["black_friday_weeks_to"] == 2
    assert row(table, None, date(2026, 11, 30))["black_friday_weeks_from"] == 0  # the week after
    assert row(table, None, date(2026, 6, 1))["black_friday_weeks_to"] == MAX_WEEKS


def test_an_event_reaches_its_locations_with_its_leads_and_lags() -> None:
    promotion = Event("promotion", date(2026, 11, 23), date(2026, 11, 26), EARLY, location_codes=frozenset({"SP1"}))
    closure = Event("closure", date(2026, 12, 7), date(2026, 12, 7), EARLY)  # every location
    table = features([promotion, closure])
    assert row(table, "SP1", date(2026, 11, 23))["event_days_promotion"] == 4
    assert row(table, "SP1", date(2026, 11, 16))["event_days_promotion_next"] == 4
    assert row(table, "SP1", date(2026, 11, 30))["event_days_promotion_previous"] == 4
    assert row(table, "RS1", date(2026, 11, 23))["event_days_promotion"] == 0
    for location in ("SP1", "RS1", "XX1", None):
        assert row(table, location, date(2026, 12, 7))["event_days_closure"] == 1


def test_only_events_known_when_the_run_was_made_count() -> None:
    late = Event("campaign", date(2026, 3, 2), date(2026, 3, 8), datetime(2026, 12, 15, tzinfo=UTC))
    deleted_before = Event("campaign", date(2026, 3, 9), date(2026, 3, 9), EARLY, datetime(2026, 12, 1, tzinfo=UTC))
    deleted_after = Event("campaign", date(2026, 3, 16), date(2026, 3, 16), EARLY, datetime(2026, 12, 15, tzinfo=UTC))
    table = features([late, deleted_before, deleted_after])
    assert row(table, "XX1", date(2026, 3, 2))["event_days_campaign"] == 0
    assert row(table, "XX1", date(2026, 3, 9))["event_days_campaign"] == 0
    assert row(table, "XX1", date(2026, 3, 16))["event_days_campaign"] == 1  # deleted after the run was made
    deleted_later_that_day = Event(
        "campaign", date(2026, 3, 23), date(2026, 3, 23), EARLY, KNOWN_BY + timedelta(hours=1)
    )
    table = features([deleted_later_that_day])  # a run made at 10:00 keeps it, at any attempt
    assert row(table, "XX1", date(2026, 3, 23))["event_days_campaign"] == 1


def test_locations_of_a_municipality_without_holidays_of_its_own_share_their_state_s() -> None:
    from horizon.ml.calendar import shared_place

    assert shared_place(Place(municipality_code="3509502")) == Place("SP")  # Campinas: no file entry
    assert shared_place(Place(municipality_code="3550308")) == Place("SP", "3550308")  # São Paulo has its own


def test_the_horizon_has_its_holidays() -> None:
    from horizon.ml.panel import periods_after

    ahead = periods_after("week", WEEKS[-1], 13)
    table = calendar_features(ahead, "week", {"SP1": Place(municipality_code="3550308")}, [], known_by=KNOWN_BY)
    assert row(table, "SP1", date(2026, 12, 21))["holidays_national"] == 1  # Natal
    assert row(table, "SP1", date(2027, 1, 25))["holidays_municipal"] == 1


@pytest.mark.parametrize(("bucket", "days"), [("day", 1), ("month", 31)])
def test_other_buckets(bucket: str, days: int) -> None:
    periods = complete_periods(bucket, AS_OF, 3)  # type: ignore[arg-type]
    table = calendar_features(periods, bucket, {None: Place()}, [], known_by=KNOWN_BY)  # type: ignore[arg-type]
    assert table.num_rows == 3
    first = np.datetime64(periods[0], "D").astype(object)
    assert row(table, None, first)["days_in_period"] in {days, 30}


def test_no_periods_or_locations_is_an_empty_table() -> None:
    empty = calendar_features(WEEKS[:0], "week", {None: Place()}, [], known_by=KNOWN_BY)
    assert empty.num_rows == 0 and empty.column_names == ["location_code", "period", *feature_names()]


def test_an_event_is_checked() -> None:
    with pytest.raises(ValueError, match="kind"):
        Event("sale", date(2026, 1, 1), date(2026, 1, 1), EARLY)
    with pytest.raises(ValueError, match="ends"):
        Event("other", date(2026, 1, 2), date(2026, 1, 1), EARLY)
    assert set(EVENT_KINDS) == {"holiday", "promotion", "campaign", "closure", "other"}


def test_a_promotion_explains_its_location_s_periods_and_a_closure_explains_none() -> None:
    week = WEEKS[30].astype(date)
    events = [
        Event("promotion", week, week + timedelta(days=2), EARLY, location_codes=frozenset({"RS1"})),
        Event("closure", week, week, EARLY, location_codes=frozenset({"XX1"})),
    ]
    table = features(events)
    series = pa.table({"item_code": ["A", "B", "C", "D"], "location_code": ["RS1", "XX1", "ZZ9", None]})
    window = WEEKS[:40]
    panel = Panel(series, "week", window, np.ones((4, 40)), np.ones((4, 40), dtype=np.int8))

    found = explained(table, panel)

    assert found.mask.shape == (4, 40)
    assert found.mask[0, 30] and found.names(0, 30) == "promotion"
    assert not found.mask[1, 30]  # a closure explains no peak
    assert not found.mask[2].any()  # a location the calendar lacks
    christmas = int(np.flatnonzero(window == np.datetime64("2025-12-22"))[0])
    assert found.mask[3, christmas] and "national_holiday" in str(found.names(3, christmas))
    assert "christmas" in str(found.names(3, christmas))


def test_a_grain_without_location_reads_the_null_location() -> None:
    panel = Panel(pa.table({"item_code": ["A"]}), "week", WEEKS, np.ones((1, 60)), np.ones((1, 60), dtype=np.int8))

    found = explained(features(), panel)

    assert found.mask[0].any() and found.mask[0].sum() < 30


def test_the_calendar_ahead_of_each_series_reaches_past_the_history() -> None:
    week = WEEKS[45].astype(date)
    events = [Event("promotion", week, week, EARLY, location_codes=frozenset({"RS1"}))]
    table = features(events)
    series = pa.table({"item_code": ["A", "B", "C"], "location_code": ["RS1", "ZZ9", "RS1"]})
    history = WEEKS[:40]
    panel = Panel(series, "week", history, np.ones((3, 40)), np.ones((3, 40), dtype=np.int8))

    ahead = known_ahead(table, panel, 10)

    assert ahead.values.shape == (2, 50, len(feature_names()))  # two locations, 40 periods and 10 ahead
    assert ahead.group[0] == ahead.group[2] != ahead.group[1]
    promotion = ahead.names.index("event_days_promotion")
    found = ahead.at(np.array([0, 0, 2]), np.array([45, 44, 45]))
    assert found[0, promotion] == 1 and found[1, promotion] == 0 and found[2, promotion] == 1
    assert np.isnan(ahead.at(np.array([1]), np.array([45]))).all()  # a location the calendar lacks
    assert np.isnan(ahead.at(np.array([0]), np.array([60]))).all()  # past the axis
