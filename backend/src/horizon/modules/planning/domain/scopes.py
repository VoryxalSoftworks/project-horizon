"""Whether what some filters of the grid name is inside a data scope (issue #562)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from horizon.core.data_scope import DataScope
from horizon.modules.planning.domain.edits import Lines
from horizon.modules.planning.domain.grid import OUTSIDE, Filter, Hierarchy


def covers(scope: DataScope, filters: Sequence[Filter], lines: Mapping[Hierarchy, Lines]) -> bool:
    """Whether every series that passes the filters is inside the scope, judged by the nodes that they name: in each
    hierarchy that the scope limits, one of the filters names only nodes at or under the scope's. `lines` has what is
    above every code of the filters. A node above the scope's is outside, also when all it has is inside."""
    for limit in scope.limits:
        hierarchy = Hierarchy(limit.hierarchy.value)
        if not any(
            all(code != OUTSIDE and lines[hierarchy].at(one, code, limit.level) in limit.codes for code in one.codes)
            for one in filters
            if one.at.hierarchy is hierarchy and one.at.level <= limit.level
        ):
            return False
    return True
