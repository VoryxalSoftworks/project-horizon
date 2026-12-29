"""What a plan answers of a metric query (issue #563), without a database."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable, Mapping
from typing import Any, cast

import pytest

from horizon.core.tenancy import TenantContext
from horizon.modules.planning.application import plan_metrics
from horizon.modules.planning.domain.errors import InvalidGridQuery
from horizon.modules.planning.domain.grid import Filter, Hierarchy, Level
from horizon.modules.planning.domain.plan_metrics import Measure, Question


class Loading(Exception):
    """The plan passed the check, and what follows would read it."""


@pytest.mark.parametrize(
    ("by", "filters", "said"),
    [
        ((Level(Hierarchy.LOCATION, 4),), (), "location hierarchy has no level 4"),
        ((), (Filter(Level(Hierarchy.CUSTOMER, 2), ("C",)),), "customer hierarchy has no level 2"),
        ((Level(Hierarchy.LOCATION, 3), Level(Hierarchy.CUSTOMER, 1)), (), None),
    ],
)
def test_a_level_that_the_plans_own_trees_lack_is_refused(
    monkeypatch: pytest.MonkeyPatch, by: tuple[Level, ...], filters: tuple[Filter, ...], said: str | None
) -> None:
    async def loaded(*args: object) -> None:
        check = cast(Callable[[Mapping[Hierarchy, int]], None], args[3])
        check({Hierarchy.LOCATION: 3})  # and no version of the others
        raise Loading

    monkeypatch.setattr(plan_metrics, "loaded", loaded)
    question = Question((Measure.CONSENSUS,), by, filters, None, None, None, None, None, 10, 1000)
    nothing = cast(Any, None)
    asked = plan_metrics.read_plan_metrics(
        nothing, nothing, TenantContext(uuid.uuid4()), uuid.uuid4(), question, start_load=nothing
    )
    with pytest.raises(Loading if said is None else InvalidGridQuery, match=said):
        asyncio.run(asked)
