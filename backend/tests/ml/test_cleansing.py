"""Panels, classes and corrections: hand-worked cases, properties on random histories, and quality against the
synthetic truth file."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest

from horizon.core.canonical.contracts import DEMAND_HISTORY, Bucket, Grain
from horizon.core.canonical.validation import arrow_schema
from horizon.ml.classification import CLASSES, NO_DEMAND, SHORT_HISTORY, classify
from horizon.ml.cleansing import EVENT, OUTLIER, STOCKOUT, CleansingSettings, cleanse, training_target
from horizon.ml.metrics import Matrix
from horizon.ml.panel import CENSORED, MISSING, OBSERVED, Panel, PanelBuilder, blocks, complete_periods
from horizon.synthetic import resolve, write_dataset

BY_ITEM = Grain(frozenset({"item_code"}), "week")
AS_OF = date(2026, 12, 7)  # a Monday


def panel(quantity: list[list[float]] | Matrix, state: object = None, bucket: Bucket = "week") -> Panel:
    matrix = np.asarray(quantity, dtype=np.float64)
    states = np.where(np.isfinite(matrix), OBSERVED, MISSING) if state is None else np.asarray(state)
    series = pa.table({"item_code": [f"S{n}" for n in range(len(matrix))]})
    return Panel(series, bucket, complete_periods(bucket, AS_OF, matrix.shape[1]), matrix, states.astype(np.int8))


def demand(rows: list[tuple[str, date, float | None, str]]) -> pa.Table:
    records = [
        {"item_code": item, "period_start": day, "quantity": quantity, "observation_state": state}
        for item, day, quantity, state in rows
    ]
    return pa.Table.from_pylist(records, schema=arrow_schema(DEMAND_HISTORY))


# ---- panel ------------------------------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("bucket", "as_of", "expected"),
    [
        ("day", date(2026, 3, 1), ["2026-02-27", "2026-02-28"]),
        ("week", date(2026, 12, 7), ["2026-11-23", "2026-11-30"]),  # a Monday: last week has ended
        ("week", date(2026, 12, 6), ["2026-11-16", "2026-11-23"]),  # a Sunday: its week has not
        ("month", date(2026, 1, 31), ["2025-11-01", "2025-12-01"]),
    ],
)
def test_the_history_ends_with_the_last_complete_period(bucket: Bucket, as_of: date, expected: list[str]) -> None:
    assert [str(day) for day in complete_periods(bucket, as_of, 2)] == expected


def test_a_panel_keeps_states_apart_and_orders_series() -> None:
    first, second = AS_OF - timedelta(days=14), AS_OF - timedelta(days=7)
    builder = PanelBuilder(BY_ITEM, as_of=AS_OF, window=3)
    builder.add(demand([("B", first, 0.0, "observed"), ("B", AS_OF, 99.0, "observed")]))  # this week: ignored
    builder.add(demand([("B", second, 2.0, "censored"), ("A", second, None, "missing"), ("A", first, 5.0, "observed")]))

    built = builder.build()

    assert built.series["item_code"].to_pylist() == ["A", "B"]
    assert built.state.tolist() == [[MISSING, OBSERVED, MISSING], [MISSING, OBSERVED, CENSORED]]
    np.testing.assert_array_equal(built.quantity, [[np.nan, 5, np.nan], [np.nan, 0, 2]])


def test_a_panel_refuses_rows_that_do_not_fit_the_grain() -> None:
    monday = AS_OF - timedelta(days=7)
    for rows in ([("A", monday, 1.0, "observed")] * 2, [("A", monday - timedelta(days=1), 1.0, "observed")]):
        with pytest.raises(ValueError, match="period"):
            PanelBuilder(BY_ITEM, as_of=AS_OF, window=3).add(demand(rows))
    builder = PanelBuilder(BY_ITEM, as_of=AS_OF, window=3)
    builder.add(demand([("A", monday, 0.0, "observed")]))
    with pytest.raises(ValueError, match="two rows"):
        builder.add(demand([("A", monday, 0.0, "observed")]))


def test_a_row_without_its_key_is_refused_rather_than_dropped() -> None:
    rows = demand([("A", AS_OF - timedelta(days=7), 1.0, "observed")])
    without = rows.set_column(rows.schema.get_field_index("item_code"), "item_code", pa.nulls(1, pa.string()))
    with pytest.raises(ValueError, match="key"):
        PanelBuilder(BY_ITEM, as_of=AS_OF, window=3).add(without)


def test_an_empty_history_has_no_series_and_no_corrections() -> None:
    built = PanelBuilder(BY_ITEM, as_of=AS_OF, window=3).build()
    assert built.quantity.shape == (0, 3)
    assert len(cleanse(built, classify(built))) == 0


# ---- classification ---------------------------------------------------------------------------------------- #


def test_series_on_each_side_of_both_limits() -> None:
    result = classify(
        panel(
            [
                [10.0, 11, 9, 10, 10, 11, 9, 10],
                [1.0, 1, 1, 1, 1, 1, 1, 30],
                [10.0, 0, 11, 0, 9, 10, 0, 10],
                [1.0, 0, 1, 0, 1, 30, 0, 1],
                [0.0] * 8,
                [np.nan] * 5 + [4.0, 4, 4],
                [-3.0] * 8,  # only returns
            ]
        )
    )
    assert [CLASSES[code] for code in result.code[:4]] == ["smooth", "erratic", "intermittent", "lumpy"]
    assert result.code[4:].tolist() == [NO_DEMAND, SHORT_HISTORY, NO_DEMAND]
    assert result.adi[2] == pytest.approx(8 / 5) and result.cv2[0] == pytest.approx(0.005)
    assert np.isnan(result.adi[4]) and np.isnan(result.cv2[4])


def test_the_limits_themselves_belong_to_the_harder_class() -> None:
    adi = np.zeros((1, 33))
    adi[0, :25] = 5.0  # 33 / 25 = 1.32
    cv2 = np.tile([17.0001, 3.0], (1, 4))  # mean 10, variance 49: 0.49, but for the rounding of a float
    assert CLASSES[classify(panel(adi)).code[0]] == "intermittent"
    assert CLASSES[classify(panel(cv2)).code[0]] == "erratic"


def test_missing_and_censored_periods_count_neither_as_periods_nor_as_zeros() -> None:
    values = np.tile([10.0, 0.0], (1, 10))
    state = np.tile([OBSERVED, CENSORED], (1, 10))
    assert classify(panel(values, state)).adi[0] == 1.0
    values[0, 1::2] = np.nan
    assert classify(panel(values)).adi[0] == 1.0


# ---- corrections ------------------------------------------------------------------------------------------- #


def test_an_outlier_is_capped_and_explained() -> None:
    values = np.full((1, 60), 100.0)
    values[0, 1::2] = 110.0
    values[0, 30], values[0, 40] = 2000.0, 1.0
    built = panel(values)

    found = cleanse(built, classify(built))

    assert found.period.tolist() == [30, 40] and found.reason.tolist() == [OUTLIER, OUTLIER]
    assert found.recorded.tolist() == [2000.0, 1.0]
    np.testing.assert_array_equal(found.corrected, found.limit)
    assert 100 < found.expected[0] < 111 and 200 < found.limit[0] < 300 and 20 < found.limit[1] < 30


def event_peaks() -> tuple[Panel, npt.NDArray[np.bool_]]:
    """Two series. Injected event peaks at 20 and 70, an injected error at 45, and a dip at 30 in an event period."""
    values = np.full((2, 100), 100.0)
    values[:, 1::2] = 110.0
    values[:, 20], values[:, 70], values[:, 45], values[:, 30] = 900.0, 1200.0, 1500.0, 1.0
    explained = np.zeros_like(values, dtype=bool)
    explained[:, [20, 30, 70]] = True
    explained[1] = False  # the second series' location has no events
    return panel(values), explained


def test_a_peak_a_known_event_explains_is_kept_and_an_error_is_capped() -> None:
    built, explained = event_peaks()
    with_events = built.with_explained(explained)

    found = cleanse(with_events, classify(with_events))
    target = training_target(with_events, found)

    first = found.series == 0
    assert found.period[first].tolist() == [20, 30, 45, 70]
    assert found.reason[first].tolist() == [EVENT, OUTLIER, OUTLIER, EVENT]
    assert target[0, 20] == 900.0 and target[0, 70] == 1200.0  # kept as recorded
    assert target[0, 45] < 300 and target[0, 30] > 20  # the error and the dip are capped
    assert found.reason[~first].tolist() == [OUTLIER] * 4  # no event: every peak is capped
    np.testing.assert_array_equal(found.corrected[found.reason == EVENT], found.recorded[found.reason == EVENT])


def test_respect_events_off_caps_every_peak() -> None:
    built, explained = event_peaks()
    with_events = built.with_explained(explained)

    found = cleanse(with_events, classify(with_events), CleansingSettings(respect_events=False))

    assert EVENT not in found.reason.tolist()
    assert found.period[found.series == 0].tolist() == [20, 30, 45, 70]


def test_without_a_calendar_nothing_is_explained() -> None:
    built, _ = event_peaks()

    assert EVENT not in cleanse(built, classify(built)).reason.tolist()


def test_the_explained_periods_must_fit_the_panel() -> None:
    built, explained = event_peaks()

    with pytest.raises(ValueError, match="shape"):
        built.with_explained(explained[:, :10])


def test_the_explained_periods_follow_the_panel_when_it_is_cut() -> None:
    built, explained = event_peaks()
    with_events = built.with_explained(explained)

    assert with_events.until(50).explained is not None
    np.testing.assert_array_equal(with_events.until(50).explained, explained[:, :50])
    np.testing.assert_array_equal(with_events.rows(slice(1, 2)).explained, explained[1:2])


def test_zeros_returns_and_steady_series_are_left_alone() -> None:
    steady = np.full(60, 10.0)
    zeros, returns, double = steady.copy(), steady.copy(), steady.copy()
    zeros[[10, 20]] = 0.0
    returns[10] = -40.0
    double[10] = 20.0  # within 225 % of the usual demand
    built = panel(np.stack([steady, zeros, returns, double]))
    assert len(cleanse(built, classify(built))) == 0


def test_a_sparse_series_is_compared_with_its_own_demand() -> None:
    values = np.zeros((1, 60))
    values[0, ::3] = 10.0
    values[0, 30] = 500.0
    built = panel(values)
    found = cleanse(built, classify(built))
    assert found.period.tolist() == [30] and found.expected[0] == pytest.approx(10.0)


def test_a_stockout_gets_the_expected_demand_and_never_less_than_was_sold() -> None:
    values = np.full((3, 60), 50.0)
    values[1] = np.where(np.arange(60) % 2, 0.0, 50.0)  # sells every other week
    state = np.full(values.shape, OBSERVED)
    state[:2, [20, 30, 40]] = CENSORED
    values[:2, [20, 30, 40]] = [5.0, 80.0, np.nan]
    values[2], state[2] = np.nan, MISSING  # a series known only from a stockout has nothing to expect
    values[2, 20], state[2, 20] = 5.0, CENSORED
    built = panel(values, state)

    found = cleanse(built, classify(built))

    assert set(found.reason.tolist()) == {STOCKOUT} and np.isnan(found.limit).all()
    every_week, every_other = found.where(found.series == 0), found.where(found.series == 1)
    assert every_week.period.tolist() == [20, 40]
    np.testing.assert_allclose(every_week.corrected, 50.0)
    assert every_other.corrected[0] == pytest.approx(values[1][state[1] == OBSERVED].mean())
    assert not (found.series == 2).any()


@pytest.mark.parametrize("periods", [80, 260])  # without and with a season
@pytest.mark.parametrize("factor", [4.0, 0.15])
def test_a_change_of_level_in_the_last_periods_is_not_an_outlier(periods: int, factor: float) -> None:
    values = np.random.default_rng(2).normal(100.0, 5.0, (50, periods))
    values[:, -4:] *= factor
    built = panel(values)
    assert not (cleanse(built, classify(built)).period >= periods - 4).any()


def test_two_outliers_in_a_row_are_still_outliers() -> None:
    values = np.random.default_rng(2).normal(100.0, 5.0, (50, 80))
    values[:, [40, 41]] *= 10
    values[:, 60], values[:, 61], values[:, 62] = 1000.0, 5.0, 1000.0  # in a row, but not on one side
    built = panel(values)
    found = cleanse(built, classify(built))
    assert np.bincount(found.period, minlength=80)[[40, 41, 60, 61, 62]].tolist() == [50] * 5


@pytest.mark.parametrize("periods", [80, 260])
@pytest.mark.parametrize("start", [30, -30])  # inside the history, and until its end
def test_a_long_stockout_keeps_the_level_around_it(periods: int, start: int) -> None:
    values = np.random.default_rng(2).normal(100.0, 5.0, (50, periods))
    out = slice(start % periods, start % periods + 30)
    values[:, start % periods - 1] *= 10  # an outlier next to it does not become the level
    state = np.full(values.shape, OBSERVED)
    values[:, out], state[:, out] = 0.0, CENSORED
    built = panel(values, state)
    target = training_target(built, cleanse(built, classify(built)))
    np.testing.assert_allclose(target[:, out].mean(axis=1), 100.0, rtol=0.15)  # the noise of a few periods


@pytest.mark.parametrize("phase", [0, 13, 26, 39])  # the gap is on the peak, the fall, the trough or the rise
@pytest.mark.parametrize("periods", [156, 260])
def test_a_long_stockout_in_a_seasonal_series_is_filled_with_its_season(periods: int, phase: int) -> None:
    season = 1 + 0.6 * np.sin(2 * np.pi * (np.arange(periods) - periods + 26 + phase) / 52.18)
    true = 100.0 * season * np.random.default_rng(2).normal(1.0, 0.1, (50, periods))
    values, state = true.copy(), np.full(true.shape, OBSERVED)
    values[:, -26:], state[:, -26:] = 0.0, CENSORED
    built = panel(values, state)
    target = training_target(built, cleanse(built, classify(built)))
    assert target[:, -26:].sum() / true[:, -26:].sum() == pytest.approx(1.0, abs=0.1)


@pytest.mark.parametrize(("bucket", "periods", "gap"), [("day", 180, 30), ("week", 156, 26), ("month", 48, 6)])
def test_a_long_stockout_in_a_steady_series_stays_near_its_level(bucket: Bucket, periods: int, gap: int) -> None:
    values = np.tile([10.0, 11.0], (1, periods // 2))
    state = np.full(values.shape, OBSERVED)
    values[:, -gap:], state[:, -gap:] = 0.0, CENSORED
    built = panel(values, state, bucket)
    target = training_target(built, cleanse(built, classify(built)))
    assert target[:, -gap:].min() > 9.5 and target[:, -gap:].max() < 11.5


def test_a_peak_that_repeats_every_year_is_mostly_kept() -> None:
    values = np.random.default_rng(3).normal(100.0, 8.0, (20, 260))
    yearly = np.arange(260) % 52 >= 49
    values[:, yearly] *= 4
    built = panel(values)
    target = training_target(built, cleanse(built, classify(built)))
    assert target[:, yearly].sum() / values[:, yearly].sum() > 0.95


def random_panel(rng: np.random.Generator, bucket: Bucket = "week", periods: int = 130) -> Panel:
    size = rng.gamma(rng.choice([0.5, 20.0], (40, 1)), 10.0, (40, periods))
    values = np.where(rng.random((40, periods)) < rng.choice([0.3, 1.0], (40, 1)), size, 0.0)
    values = np.where(rng.random(values.shape) < 0.02, values * 20, values)
    state = rng.choice([MISSING, OBSERVED, CENSORED], values.shape, p=[0.05, 0.9, 0.05])
    state[np.arange(periods) < rng.integers(0, periods, (40, 1))] = MISSING  # launched during the history
    return panel(np.where(state == MISSING, np.nan, values), state, bucket)


@pytest.mark.parametrize("bucket", ["day", "week", "month"])
@pytest.mark.parametrize("seed", range(5))
def test_every_change_has_one_reason_and_can_be_undone(seed: int, bucket: Bucket) -> None:
    built = random_panel(np.random.default_rng(seed), bucket)
    recorded = built.quantity.copy()
    found = cleanse(built, classify(built))
    target = training_target(built, found)

    changed = np.argwhere(~((target == recorded) | (np.isnan(target) & np.isnan(recorded))))
    np.testing.assert_array_equal(changed, np.stack([found.series, found.period], axis=1))
    assert len(found) > 0 and np.isfinite(found.corrected).all() and np.isfinite(found.expected).all()
    np.testing.assert_array_equal(np.isnan(found.limit), found.reason == STOCKOUT)
    np.testing.assert_array_equal(built.quantity, recorded)  # the recorded demand is not touched
    np.testing.assert_array_equal(recorded[found.series, found.period], found.recorded)
    np.testing.assert_array_equal(training_target(built, found.where(np.zeros(len(found), dtype=bool))), recorded)
    kept = np.arange(len(found)) % 2 == 0
    undone = training_target(built, found.where(kept))
    np.testing.assert_array_equal(undone[found.series[~kept], found.period[~kept]], found.recorded[~kept])


def test_corrections_do_not_depend_on_the_other_series(monkeypatch: pytest.MonkeyPatch) -> None:
    built = random_panel(np.random.default_rng(1))
    together = cleanse(built, classify(built))
    classes = classify(built)
    monkeypatch.setattr("horizon.ml.panel.BLOCK_CELLS", 7 * 130)
    assert [block.stop for block in blocks(built)][:2] == [7, 14]
    for name in ("code", "adi", "cv2"):
        np.testing.assert_array_equal(getattr(classify(built), name), getattr(classes, name))
    apart = cleanse(built, classes)
    for name in together.__slots__:
        np.testing.assert_array_equal(getattr(together, name), getattr(apart, name))


def test_each_kind_of_correction_can_be_turned_off() -> None:
    built = random_panel(np.random.default_rng(1))
    classes = classify(built)
    assert set(cleanse(built, classes, CleansingSettings(outliers=False)).reason.tolist()) == {STOCKOUT}
    assert set(cleanse(built, classes, CleansingSettings(stockouts=False)).reason.tolist()) == {OUTLIER}
    for k in (0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="k must be a positive number"):
            CleansingSettings(outlier_k=k)


def test_later_periods_change_nothing_about_an_earlier_as_of_date() -> None:
    whole = random_panel(np.random.default_rng(5), periods=160)
    days = [date.fromisoformat(str(day)) for day in whole.periods]
    names = ["missing", "observed", "censored"]
    cells = [(s, p) for s in range(40) for p in range(160) if whole.state[s, p] != MISSING]
    rows = [(f"S{s:02d}", days[p], float(whole.quantity[s, p]), names[whole.state[s, p]]) for s, p in cells]
    as_of = days[120]

    results = []
    for visible in (rows, [row for row in rows if row[1] < as_of]):
        builder = PanelBuilder(BY_ITEM, as_of=as_of, window=110)
        builder.add(demand(visible))
        built = builder.build()
        classes = classify(built)
        results.append((built, classes, cleanse(built, classes)))

    (with_future, classes, found), (without, classes_without, found_without) = results
    assert with_future.series.equals(without.series) and len(found) > 0
    np.testing.assert_array_equal(classes.code, classes_without.code)
    for name in found.__slots__:
        np.testing.assert_array_equal(getattr(found, name), getattr(found_without, name))


# ---- quality against the truth file ------------------------------------------------------------------------ #


@pytest.fixture(scope="module")
def synthetic(tmp_path_factory: pytest.TempPathFactory) -> tuple[Panel, Matrix, np.ndarray]:
    """Three years of synthetic demand as recorded, its true demand, and each series' generated class."""
    out: Path = tmp_path_factory.mktemp("synthetic")
    write_dataset(resolve("tiny", series=1000, years=3), out)
    truth = pq.read_table(out / "truth/truth.parquet")
    keys = ["item_code", "location_code", "customer_code", "channel_code"]
    last = pc.max(truth["period_start"]).as_py()

    def build(table: pa.Table) -> Panel:
        builder = PanelBuilder(Grain(frozenset(keys), "week"), as_of=last + timedelta(days=7), window=156)
        builder.add(table)
        return builder.build()

    def names(table: pa.Table) -> list[str]:
        return ["|".join(row[key] for key in keys) for row in table.select(keys).to_pylist()]

    recorded = build(pq.read_table(out / "canonical/demand_history.parquet"))
    true = build(
        truth.select([*keys, "period_start"])
        .append_column("quantity", truth["true_demand"].cast(pa.float64()))
        .append_column("observation_state", pa.array(["observed"] * truth.num_rows))
    )
    classes = truth.group_by(keys).aggregate([("demand_class", "min")])
    generated = dict(zip(names(classes), classes["demand_class_min"].to_pylist(), strict=True))
    row = {name: number for number, name in enumerate(names(true.series))}
    series = names(recorded.series)
    return recorded, true.quantity[[row[name] for name in series]], np.array([generated[name] for name in series])


def test_generated_classes_are_recognised(synthetic: tuple[Panel, Matrix, np.ndarray]) -> None:
    recorded, _, generated = synthetic
    code = classify(recorded).code
    enough = (recorded.state == OBSERVED).sum(axis=1) >= 52
    for name, share in (("smooth", 0.95), ("intermittent", 0.9)):
        mine = enough & (generated == name)
        assert (code[mine] == CLASSES.index(name)).mean() > share, name


def test_outliers_are_found_and_ordinary_demand_is_kept(synthetic: tuple[Panel, Matrix, np.ndarray]) -> None:
    recorded, _, generated = synthetic
    rng = np.random.default_rng(1)
    demanded = (recorded.state == OBSERVED) & (recorded.quantity > 0)
    usual = np.nanmean(np.where(demanded, recorded.quantity, np.nan), axis=1, keepdims=True)
    planted = demanded & (rng.random(demanded.shape) < 0.01)
    values = np.where(planted, recorded.quantity * 5 + 3 * usual, recorded.quantity)
    built = Panel(recorded.series, "week", recorded.periods, values, recorded.state)

    found = cleanse(built, classify(built), CleansingSettings(stockouts=False))

    flagged = np.zeros_like(planted)
    flagged[found.series, found.period] = True
    target = training_target(built, found)
    smooth = (generated == "smooth")[:, None]
    assert (flagged & planted & smooth).sum() / (planted & smooth).sum() > 0.95
    for name in ("smooth", "erratic", "intermittent", "lumpy"):
        ordinary = demanded & ~planted & (generated == name)[:, None]
        assert (flagged & ordinary).sum() / ordinary.sum() < 0.02, name
        assert target[ordinary].sum() / values[ordinary].sum() > 0.97, name


def test_stockouts_are_filled_close_to_the_true_demand(synthetic: tuple[Panel, Matrix, np.ndarray]) -> None:
    recorded, true, _ = synthetic
    target = training_target(recorded, cleanse(recorded, classify(recorded)))
    out = recorded.state == CENSORED
    assert np.nansum(recorded.quantity[out]) / true[out].sum() < 0.4
    assert 0.9 < np.nansum(target[out]) / true[out].sum() < 1.1
