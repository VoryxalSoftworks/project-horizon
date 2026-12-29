"""Which run the models of a new one are compared with (#402, 04-forecasting-engine §7): its scope's published run when
the new one is asked for, or due. Light: the API and the scheduler run it, without the `ml` group."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from uuid import UUID

from horizon.core.canonical.contracts import Grain
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.forecasting.domain.errors import InvalidRunRequest
from horizon.modules.forecasting.domain.runs import RunRecord, RunRequest, RunStatus
from horizon.modules.forecasting.infrastructure import runs_table
from horizon.modules.ingestion import api as ingestion


async def comparable(
    unit_of_work: UnitOfWork, context: TenantContext, before: RunRecord, *, grain: Grain, as_of: date, holdout: int
) -> bool:
    """Whether a run of `grain` as of `as_of`, whose holdout is of `holdout` periods, may be compared with `before`:
    it is completed, of the same series and periods, and has chosen without that holdout."""
    if before.status is not RunStatus.COMPLETED or not before.chose_before(as_of, holdout, grain.bucket):
        return False
    return (await ingestion.get_snapshot(unit_of_work, context, before.snapshot_id)).grain == grain


async def with_previous_run(
    unit_of_work: UnitOfWork, context: TenantContext, request: RunRequest, run_id: UUID
) -> RunRequest:
    """`request` with the run it is compared with, and with the pins of its scope's published run unless it says which
    it has. From then on they are the request's: a later publication does not change them, nor does asking again for
    `run_id` once it is registered. Raises `InvalidRunRequest` for a pin by a key that the data does not have; one of
    the published run's pins may have such a key when the data has changed, and then pins nothing. The same goes for a
    pinned model that cannot make a run this long: refused in the request, left out of the published run's pins. In its
    own short transactions, as `run_requests.check_snapshot`."""
    snapshot = await ingestion.get_snapshot(unit_of_work, context, request.snapshot_id)
    if unknown := {key for pin in request.pins or () for key in pin.codes} - snapshot.grain.keys:
        raise InvalidRunRequest(f"the data has no {', '.join(sorted(unknown))} to pin a model by")
    request.check_pins()
    async with unit_of_work.transaction(context) as connection:
        registered = await runs_table.get_run(connection, run_id)
        if registered is not None:
            return replace(request, previous_run_id=registered.compared_run_id, pins=registered.pins)
        published = await runs_table.published_run_id(connection, request.scope)
        before = None if published is None else await runs_table.get_run(connection, published)
    if before is None:
        return request
    same = await comparable(
        unit_of_work, context, before, grain=snapshot.grain, as_of=request.as_of, holdout=request.backtest_horizon
    )
    return replace(
        request,
        previous_run_id=before.id if same else None,
        pins=request.pins_of_published(before.pins) if request.pins is None else request.pins,
    )
