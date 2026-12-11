"""Counter-based uniforms: a pure function of (seed, stream, keys), so any block can draw them alone."""

import numpy as np

from horizon.synthetic.counter_rng import uniform


def test_same_inputs_give_the_same_numbers() -> None:
    keys = np.arange(1_000)
    assert np.array_equal(uniform(42, 1, keys), uniform(42, 1, keys))


def test_a_value_does_not_depend_on_its_neighbours() -> None:
    keys = np.arange(1_000)
    assert np.array_equal(uniform(42, 1, keys)[500:510], uniform(42, 1, keys[500:510]))


def test_values_are_in_the_unit_interval_and_look_uniform() -> None:
    values = uniform(7, 3, np.arange(200_000))
    assert values.min() >= 0.0 and values.max() < 1.0
    assert abs(values.mean() - 0.5) < 0.005
    counts = np.histogram(values, bins=10, range=(0.0, 1.0))[0]
    assert counts.min() > 19_000 and counts.max() < 21_000


def test_seed_stream_and_each_key_change_the_numbers() -> None:
    keys = np.arange(10_000)
    base = uniform(42, 1, keys)
    for other in (uniform(43, 1, keys), uniform(42, 2, keys), uniform(42, 1, keys + 1)):
        assert abs(np.corrcoef(base, other)[0, 1]) < 0.05
    assert not np.array_equal(uniform(42, 1, 3, keys), uniform(42, 1, keys, 3))  # key order matters


def test_keys_broadcast_like_numpy() -> None:
    rows = np.arange(4)[:, None]
    columns = np.arange(6)[None, :]
    grid = uniform(1, 1, rows, columns)
    assert grid.shape == (4, 6)
    assert grid[2, 5] == uniform(1, 1, np.array([2]), np.array([5]))[0]
