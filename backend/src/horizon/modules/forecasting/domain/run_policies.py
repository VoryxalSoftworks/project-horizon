"""The inventory policies of a run, as its projection holds them (06-inventory-optimization §4; #455). The inventory
module computes them in a step of the run, and the names here are those of its lake table `inventory_policies`."""

from __future__ import annotations

from dataclasses import dataclass, fields

from horizon.modules.forecasting.domain.errors import ForecastingError


@dataclass(frozen=True, slots=True)
class RunPolicy:
    """An item-location's levels, every number they came from, and where each was set (`*_basis`, any text)."""

    item_code: str
    location_code: str | None
    demand_type: str | None
    segment: str
    demand_class: str | None
    service_level: float
    service_level_basis: str
    lead_time_days: float | None
    lead_time_basis: str | None
    lead_time_deviation_days: float
    lead_time_deviation_basis: str
    review_days: float
    review_basis: str
    expected_demand: float | None
    lead_time_demand: float | None
    deviation: float | None
    period_correlation: float
    period_correlation_basis: str
    series_correlation: float
    series_correlation_basis: str
    method: str | None
    order_up_to: float | None
    safety_stock: float | None
    reorder_point: float | None
    uncomputed: str | None


POLICY_KEYS = ("item_code", "location_code", "demand_type")  # empty in the projection where the run has none
POLICY_VALUES = tuple(field.name for field in fields(RunPolicy) if field.name not in POLICY_KEYS)


class RunWithoutPolicies(ForecastingError):
    """The run has none in the serving store: it was made before #33, or loaded before #455 and not again
    since, or retention deleted them."""

    code = "run_without_inventory_policies"
    status = 409
    title = "Forecast run has no inventory policies"
