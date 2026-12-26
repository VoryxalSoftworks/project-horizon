"""The history a run was made from, for the steps other modules add to it (06-inventory-optimization §5)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from uuid import UUID

import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc

from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml.cleansing import REASONS, STOCKOUT
from horizon.ml.panel import CENSORED, SEASON_LENGTH, Panel, PanelBuilder, complete_periods
from horizon.modules.forecasting.application.profiling import read_corrections
from horizon.modules.forecasting.application.run_tables import read_history
from horizon.modules.forecasting.application.runs import RunSettings, get_run
from horizon.modules.forecasting.application.series_totals import SeriesTotals
from horizon.modules.forecasting.domain.runs import RunNotRunning, RunStatus
from horizon.modules.ingestion import api as ingestion


@dataclass(frozen=True, slots=True)
class RunHistory:
    """The recorded demand of the run's window, with the stockouts the run found marked, and the value and quantity of
    each series in the last season before the as-of date: NaN where the history does not say."""

    panel: Panel
    value: npt.NDArray[np.float64]
    quantity: npt.NDArray[np.float64]


async def run_history(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, run_id: UUID
) -> RunHistory:
    """Read it again from the run's snapshot, which never changes. The run must be profiled. Raises `RunNotFound`, and
    `RunNotRunning` for a run that failed or was cancelled."""
    run = await get_run(unit_of_work, context, run_id)
    if run.status not in (RunStatus.RUNNING, RunStatus.COMPLETED):
        raise RunNotRunning(f"the run is {run.status.value}")
    window = RunSettings.from_configuration(run.configuration).window
    snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
    grain = snapshot.grain
    builder = PanelBuilder(grain, as_of=run.as_of, window=window)
    season = complete_periods(grain.bucket, run.as_of, min(window, SEASON_LENGTH[grain.bucket]))
    totals = SeriesTotals(sorted(grain.keys), season)
    await read_history(storage, context, snapshot, builder, also=totals.add)
    corrections = await read_corrections(storage, context, run_id)

    def build() -> RunHistory:
        panel = with_stockouts(builder.build(), corrections)
        value, quantity, _ = totals.recorded(panel.series)
        return RunHistory(panel, value, quantity)

    return await asyncio.to_thread(build)


def with_stockouts(panel: Panel, corrections: pa.Table) -> Panel:
    """`panel` with the periods the run corrected as stockouts censored."""
    keys = panel.series.column_names
    stockouts = corrections.filter(pc.equal(corrections.column("reason"), pa.scalar(REASONS[STOCKOUT])))
    numbered = panel.series.append_column("__row", pa.array(np.arange(panel.series.num_rows)))
    found = stockouts.select([*keys, "period_start"]).join(numbered, keys=keys, join_type="inner")
    period = np.searchsorted(panel.periods, found.column("period_start").to_numpy().astype("datetime64[D]"))
    state = panel.state.copy()
    state[found.column("__row").to_numpy(), period] = CENSORED
    return replace(panel, state=state)
