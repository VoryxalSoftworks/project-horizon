"""The safety stock, reorder point and order-up-to level of every item-location of a run (06-inventory-optimization §4).

A step of the forecast run, after its segments and its forecast: it writes the table `inventory_policies`, so the run's
output manifest covers it and it never changes. A row has every number its levels came from, and where each was set. It
uses the policies saved and the master data loaded before the run was registered, so a retry sees the same ones and
later ones count from the next run on.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import astuple, dataclass, replace
from typing import Any
from uuid import UUID

import numpy as np
import numpy.typing as npt
import pyarrow as pa

from horizon.core.canonical.contracts import Bucket
from horizon.core.lake import TenantLake
from horizon.core.platform.object_storage import ObjectStorage
from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.ml.classification import CLASSES, INTERMITTENT, LUMPY
from horizon.ml.panel import periods_after
from horizon.ml.safety_stock import METHOD, Correlation, Demand, Levels, Terms, correlation, leading, levels, spread
from horizon.modules.catalog import api as catalog
from horizon.modules.forecasting import api as forecasting
from horizon.modules.ingestion import api as ingestion
from horizon.modules.inventory.application.segments import read_segments
from horizon.modules.inventory.domain.policies import (
    NOTHING,
    REVIEW_DAYS,
    ItemLocation,
    PolicySet,
    PolicyValues,
)
from horizon.modules.inventory.infrastructure import policies_table

POLICIES = "inventory_policies"
SEGMENT, OWN, LOADED, DEFAULT = "segment", "item_location", "master_data", "default"
STANDARD, CONSTANT = "standard", "constant"
logger = logging.getLogger("horizon.inventory")

_KEYS = ("item_code", "location_code", "demand_type")  # of a segment, and so of a row
_SERIES = (*_KEYS, "customer_code", "channel_code")
_FIELDS: list[pa.Field[pa.DataType]] = [
    pa.field("item_code", pa.string(), nullable=False),
    pa.field("location_code", pa.string()),  # null when the history has no locations
    pa.field("demand_type", pa.string()),  # the one its segment used
    pa.field("segment", pa.string(), nullable=False),  # AX to CZ
    pa.field("demand_class", pa.string()),  # of the series with most of its demand; null for one without a class
    pa.field("service_level", pa.float64(), nullable=False),  # cycle service level, 0 to 1
    pa.field("service_level_basis", pa.string(), nullable=False),  # segment, or item_location when overridden
    pa.field("lead_time_days", pa.float64()),
    pa.field("lead_time_basis", pa.string()),  # item_location, master_data or default; null without one
    pa.field("lead_time_deviation_days", pa.float64(), nullable=False),
    pa.field("lead_time_deviation_basis", pa.string(), nullable=False),  # or constant: nobody set one, so 0
    pa.field("review_days", pa.float64(), nullable=False),
    pa.field("review_basis", pa.string(), nullable=False),  # or standard: nobody set one, so weekly
    pa.field("expected_demand", pa.float64()),  # over the lead time and the review period
    pa.field("lead_time_demand", pa.float64()),  # expected over the lead time
    pa.field("deviation", pa.float64()),  # of the demand over the lead time and the review period
    pa.field("period_correlation", pa.float64(), nullable=False),  # of the backtest's errors, between periods
    pa.field("period_correlation_basis", pa.string(), nullable=False),  # demand_class, all, or none: independent
    pa.field("series_correlation", pa.float64(), nullable=False),  # and between the series of an item-location
    pa.field("series_correlation_basis", pa.string(), nullable=False),
    pa.field("method", pa.string()),  # gamma or simulation; null without levels
    pa.field("order_up_to", pa.float64()),
    pa.field("safety_stock", pa.float64()),  # order_up_to - expected_demand
    pa.field("reorder_point", pa.float64()),  # lead_time_demand + safety_stock
    pa.field("uncomputed", pa.string()),  # why there are no levels: no_lead_time, horizon_too_short or no_forecast
]
POLICIES_SCHEMA = pa.schema(_FIELDS)


@dataclass(frozen=True, slots=True)
class RunForecast:
    """What the levels come from, as the run stored it."""

    segments: pa.Table
    forecast: pa.Table
    errors: pa.Table | None  # None for a run that does not average models
    selection: pa.Table
    bucket: Bucket
    horizon: int
    backtest_horizon: int


async def compute_levels(
    unit_of_work: UnitOfWork, storage: ObjectStorage, context: TenantContext, run_id: UUID
) -> list[str]:
    """Write the run's `inventory_policies` and return its name, once the run is forecast and segmented. Repeating it
    changes nothing."""
    run = await forecasting.get_run(unit_of_work, context, run_id)
    async with unit_of_work.transaction(context) as connection:
        policies = await policies_table.read_policies(connection, before=run.created_at)
    table = await catalog.read_item_locations(unit_of_work, context, before=run.created_at)
    policies = replace(policies, loaded=await asyncio.to_thread(_loaded, table))
    tables = forecasting.RunTables(TenantLake(storage, context), run_id, await asyncio.to_thread(_inputs, policies))
    if await tables.finished(POLICIES) is None:
        snapshot = await ingestion.get_snapshot(unit_of_work, context, run.snapshot_id)
        lake = tables.lake
        scored = await lake.has_table(lake.layout.forecast_run_table(run_id, forecasting.FORECAST_ERRORS))
        stored = RunForecast(
            segments=await read_segments(storage, context, run_id),
            forecast=await forecasting.read_forecast(storage, context, run_id),
            errors=await forecasting.read_forecast_errors(storage, context, run_id) if scored else None,
            selection=await forecasting.read_selection(storage, context, run_id),
            bucket=snapshot.grain.bucket,
            horizon=run.horizon,
            backtest_horizon=forecasting.RunSettings.from_configuration(run.configuration).backtest.horizon,
        )
        table = await asyncio.to_thread(levels_of, stored, policies)
        await tables.write(POLICIES, table)
        reasons = Counter(reason for reason in table.column("uncomputed").to_pylist() if reason)
        logger.info(
            "inventory policies computed",
            extra={
                "run_id": str(run_id),
                "item_locations": table.num_rows,
                "uncomputed": dict(reasons),
            },
        )
    return [POLICIES]


async def read_run_policies(storage: ObjectStorage, context: TenantContext, run_id: UUID) -> pa.Table:
    """The run's `inventory_policies` (`POLICIES_SCHEMA`). Raises `InvalidLakePath` for a run without them: one made
    before this step, or another tenant's."""
    lake = TenantLake(storage, context)
    return await lake.read_table(lake.layout.forecast_run_table(run_id, POLICIES))


def _loaded(rows: pa.Table) -> dict[ItemLocation, PolicyValues]:
    names = ("item_code", "location_code", "lead_time_days", "lead_time_deviation_days", "review_days")
    return {ItemLocation(item, location): PolicyValues(*days) for item, location, *days in _rows(rows, names)}


def _inputs(policies: PolicySet) -> bytes:
    """What the table is made from besides the run: the method, and all that the tenant had set."""
    own = [[policy.of.item_code, policy.of.location_code, *astuple(policy.values)] for policy in policies.own]
    inputs = {"method": METHOD, "policies_sha256": _digest([astuple(policies.defaults), own])}
    if policies.loaded:  # not named without any, so a run made before this source existed has the same inputs
        loaded = [[of.item_code, of.location_code, *astuple(values)] for of, values in policies.loaded.items()]
        inputs["item_locations_sha256"] = _digest(loaded)
    return json.dumps(inputs, sort_keys=True).encode()


def _digest(told: list[Any]) -> str:
    return hashlib.sha256(json.dumps(told).encode()).hexdigest()


def levels_of(stored: RunForecast, policies: PolicySet) -> pa.Table:
    segments = stored.segments
    places = _rows(segments, _KEYS)
    demand, classes, errors = _demand(stored, {key: number for number, key in enumerate(places)})
    count = len(places)
    leaders = leading(demand, count)
    tied = correlation(errors, spread(demand).mean(axis=1), demand.group, classes, leaders)

    own = {policy.of: policy.values for policy in policies.own}
    of = [ItemLocation(item or "", location) for item, location, _ in places]
    set_here = (OWN, [own.get(one, NOTHING) for one in of])
    sources = (
        set_here,
        (LOADED, [policies.loaded.get(one, NOTHING) for one in of]),
        (DEFAULT, [policies.defaults] * count),
    )
    nothing = np.full(count, np.nan)
    lead, lead_basis = _first(sources, "lead_time_days", nothing, None)
    varies, varies_basis = _first(sources, "lead_time_deviation_days", np.zeros(count), CONSTANT)
    review, review_basis = _first(sources, "review_days", np.full(count, REVIEW_DAYS), STANDARD)
    by_segment = segments.column("service_level").to_numpy()
    service, service_basis = _first((set_here,), "service_level", by_segment, SEGMENT)

    found = levels(demand, tied, Terms(lead, varies, review, service))
    columns = {
        **{name: segments.column(name) for name in _KEYS},
        "segment": pa.array(["".join(pair) for pair in _rows(segments, ("abc", "xyz"))], pa.string()),
        "demand_class": pa.array([_class(classes, leader) for leader in leaders], pa.string()),
        "service_level": service,
        "service_level_basis": pa.array(service_basis, pa.string()),
        "lead_time_days": pa.array(lead, from_pandas=True),  # NaN is null
        "lead_time_basis": pa.array(lead_basis, pa.string()),
        "lead_time_deviation_days": varies,
        "lead_time_deviation_basis": pa.array(varies_basis, pa.string()),
        "review_days": review,
        "review_basis": pa.array(review_basis, pa.string()),
        **_level_columns(found, tied),
    }
    return pa.table([columns[field.name] for field in POLICIES_SCHEMA], schema=POLICIES_SCHEMA)


def _level_columns(found: Levels, tied: Correlation) -> dict[str, object]:
    return {
        "expected_demand": pa.array(found.expected, from_pandas=True),
        "lead_time_demand": pa.array(found.lead_time_demand, from_pandas=True),
        "deviation": pa.array(found.deviation, from_pandas=True),
        "period_correlation": tied.periods,
        "period_correlation_basis": pa.array(tied.periods_basis, pa.string()),
        "series_correlation": tied.series,
        "series_correlation_basis": pa.array(tied.series_basis, pa.string()),
        "method": pa.array(found.method, pa.string()),
        "order_up_to": pa.array(found.order_up_to, from_pandas=True),
        "safety_stock": pa.array(found.safety_stock, from_pandas=True),
        "reorder_point": pa.array(found.reorder_point, from_pandas=True),
        "uncomputed": pa.array(found.uncomputed, pa.string()),
    }


def _first(
    sources: Sequence[tuple[str, Sequence[PolicyValues]]],
    name: str,
    otherwise: npt.NDArray[np.float64],
    basis: str | None,
) -> tuple[npt.NDArray[np.float64], list[str | None]]:
    """The value of the first of `sources` that has one for the item-location, else `otherwise`; and which of them each
    is. A source has its basis and what it says of each item-location."""
    values, bases = np.array(otherwise, dtype=np.float64), [basis] * len(otherwise)
    for source, told in reversed(sources):  # the first one is written last
        for number, here in enumerate(told):
            value = getattr(here, name)
            if value is not None:
                values[number], bases[number] = value, source
    return values, bases


def _rows(table: pa.Table, keys: tuple[str, ...]) -> list[tuple[Any, ...]]:
    return list(zip(*(table.column(key).to_pylist() for key in keys), strict=True))


def _demand(
    stored: RunForecast, places: dict[tuple[str | None, ...], int]
) -> tuple[Demand, npt.NDArray[np.int64], npt.NDArray[np.float64] | None]:
    """The forecast of the series behind the segments, with their class (past `CLASSES` for one without) and what the
    backtest missed (series, origins, lags). An item-location with two demand types uses only its segment's."""
    horizon = stored.horizon
    first = np.arange(0, stored.forecast.num_rows, horizon)  # a row per series and lag, in this order
    series = _rows(stored.forecast.take(first), _SERIES)
    places_of = [places.get(key[: len(_KEYS)], -1) for key in series]
    kept = np.flatnonzero(np.array(places_of, dtype=np.int64) >= 0)

    def periods(name: str) -> npt.NDArray[np.float64]:
        found: npt.NDArray[np.float64] = stored.forecast.column(name).to_numpy().reshape(-1, horizon)[kept]
        return found

    named = {name: code for code, name in enumerate(CLASSES)}
    selected = stored.selection.column("demand_class").to_pylist()
    class_of = dict(zip(_rows(stored.selection, _SERIES), selected, strict=True))
    classes = np.array([named.get(class_of[series[row]] or "", len(CLASSES)) for row in kept], dtype=np.int64)

    errors = None
    if stored.errors is not None:
        if _rows(stored.errors, _SERIES) != series:
            raise forecasting.RunInputsChanged("the run's forecast errors are of other series")
        missed = forecasting.errors_of(stored.errors)
        errors = missed.reshape(len(series), -1, stored.backtest_horizon)[kept]
    demand = Demand(
        point=periods("forecast"),
        low=periods("p10"),
        middle=periods("p50"),
        high=periods("p90"),
        group=np.array(places_of, dtype=np.int64)[kept],
        simulated=np.isin(classes, (INTERMITTENT, LUMPY)),
        days=_days(stored),
    )
    return demand, classes, errors


def _days(stored: RunForecast) -> npt.NDArray[np.float64]:
    """The length of each period of the forecast."""
    if not stored.forecast.num_rows:
        return np.ones(stored.horizon)
    starts = stored.forecast.column("period_start").slice(0, stored.horizon).to_numpy().astype("datetime64[D]")
    ends = np.append(starts[1:], periods_after(stored.bucket, starts[-1], 1))
    return np.asarray((ends - starts).astype(np.int64), dtype=np.float64)


def _class(classes: npt.NDArray[np.int64], leader: int) -> str | None:
    return CLASSES[classes[leader]] if leader >= 0 and classes[leader] < len(CLASSES) else None
