"""The sums of the forecast value added (issue #32): what each turn of edits did to the error of the nodes of a level.
Only the worker imports it: the API's image has no numpy."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

from horizon.modules.planning.domain.fva import Counted, LevelResult

Matrix = npt.NDArray[np.float64]  # by node or row, by period
Places = npt.NDArray[np.int64]


@dataclass(frozen=True, slots=True)
class Nodes:
    """What was forecast for each node and what it sold, in the periods where that is known: zero elsewhere, in both."""

    forecast: Matrix
    sold: Matrix


@dataclass(frozen=True, slots=True)
class Added:
    """What the turns added, a row for a turn and a node, zero where the node's actuals are not known."""

    turn: Places
    node: Places
    values: Matrix


def grouped(nodes: Nodes, added: Added, groups: Places, count: int) -> tuple[Nodes, Added]:
    """The same added up by the group of each node. Several rows of one turn and group become one."""
    above = Nodes(_sums(nodes.forecast, groups, count), _sums(nodes.sold, groups, count))
    keys, places = np.unique(added.turn * count + groups[added.node], return_inverse=True)
    return above, Added(keys // count, keys % count, _sums(added.values, places, len(keys)))


def _sums(values: Matrix, groups: Places, count: int) -> Matrix:
    found = np.empty((count, values.shape[1]))
    for period in range(values.shape[1]):
        found[:, period] = np.bincount(groups, weights=values[:, period], minlength=count)
    return found


class Tally:
    """The errors of one level, added up over sets of nodes that have none in common."""

    def __init__(self, adjusters: int, periods: int) -> None:
        self._sold = np.zeros(periods)
        self._forecast = np.zeros(periods)
        self._plan = np.zeros(periods)
        self._gained = np.zeros((adjusters, periods))

    def add(self, nodes: Nodes, added: Added, *, turns: Sequence[int]) -> None:
        """`turns` has the adjuster of each turn, in order. `added` has one row at most for a turn and a node."""
        value = nodes.forecast.copy()
        error = np.abs(value - nodes.sold)
        self._sold += nodes.sold.sum(axis=0)
        self._forecast += error.sum(axis=0)
        order = np.argsort(added.turn, kind="stable")
        numbers, starts = np.unique(added.turn[order], return_index=True)
        ends = [*starts[1:], len(order)]
        for turn, start, end in zip(numbers, starts, ends if len(starts) else [], strict=True):
            rows = order[start:end]
            touched = added.node[rows]
            value[touched] += added.values[rows]
            after = np.abs(value[touched] - nodes.sold[touched])
            self._gained[turns[turn]] += (error[touched] - after).sum(axis=0)
            error[touched] = after
        self._plan += error.sum(axis=0)

    def result(self, counted: Counted | None = None) -> LevelResult:
        def row(values: npt.NDArray[np.float64]) -> tuple[float, ...]:
            return tuple(float(one) for one in values)

        none = (0,) * len(self._sold)
        return LevelResult(
            row(self._sold),
            row(self._forecast),
            row(self._plan),
            tuple(row(one) for one in self._gained),
            counted or Counted(none, none, none),
        )
