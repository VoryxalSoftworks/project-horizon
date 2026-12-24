"""How far ahead a run's backtest went: past it, nothing measured the forecast or its range (issue #418,
04-forecasting-engine §9). Light: the API runs it, without the `ml` group."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from horizon.modules.forecasting.infrastructure import runs_table


async def tested_periods_in(connection: AsyncConnection, run_id: UUID) -> int:
    """The horizon of the run's backtest, in periods, inside the caller's transaction; 0 when it cannot be told."""
    run = await runs_table.get_run(connection, run_id)
    settings = None if run is None else run.configuration.get("backtest")
    horizon = settings.get("horizon") if isinstance(settings, dict) else None
    return horizon if isinstance(horizon, int) else 0


def run_tested_periods() -> Callable[[AsyncConnection, UUID], Awaitable[int]]:
    """`tested_periods_in` as a dependency of another module's route."""
    return tested_periods_in
