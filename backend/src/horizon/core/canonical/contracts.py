"""Canonical dataset contracts, version 1.

A contract names a dataset's columns, their types and whether they are required, its business key, and for
a fact dataset the keys and period its grain is made of. Versioning (canonical-contracts.md): within a
version only optional columns may be added; anything else is a new version, and readers keep the old one
until every writer has moved.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from horizon.core.errors import HorizonError

ColumnType = Literal["string", "date", "int64", "float64"]
Bucket = Literal["day", "week", "month"]

BUCKETS: tuple[Bucket, ...] = ("day", "week", "month")
CODE_MAX_LENGTH = 64
OBSERVATION_STATES = ("observed", "censored", "missing")
DEMAND_TYPES = ("order", "shipment", "invoice", "pos")
HIERARCHIES = ("product", "location", "customer", "channel")
# Brazilian states (UF) and the first two digits of the IBGE code of their municipalities.
STATE_CODES = {
    "RO": "11", "AC": "12", "AM": "13", "RR": "14", "PA": "15", "AP": "16", "TO": "17",
    "MA": "21", "PI": "22", "CE": "23", "RN": "24", "PB": "25", "PE": "26", "AL": "27", "SE": "28", "BA": "29",
    "MG": "31", "ES": "32", "RJ": "33", "SP": "35",
    "PR": "41", "SC": "42", "RS": "43",
    "MS": "50", "MT": "51", "GO": "52", "DF": "53",
}  # fmt: skip
STATES = tuple(sorted(STATE_CODES))
MUNICIPALITY_CODE = r"[1-5][0-9]{6}"  # IBGE: the state's two digits, four more and a check digit
MAX_LEVELS = 8
MAX_DAYS = 3650.0  # the longest lead time or review period: ten years
MIN_FACTOR, MAX_FACTOR = 1e-9, 1e9  # of a unit conversion, whose inverse is used too
MIN_LOT = 0.000001  # above zero: quantities are rounded to six decimals


class InvalidGrain(HorizonError):
    """A declared grain names keys the dataset does not have, leaves out a required one, or has no bucket."""

    code = "invalid_grain"
    status = 422
    title = "Invalid grain"


@dataclass(frozen=True, slots=True)
class Column:
    name: str
    type: ColumnType
    required: bool
    description: str
    allowed: tuple[str, ...] = ()  # a string column takes only these values
    code: bool = False  # a business code: 1 to 64 characters, no surrounding whitespace, no NUL
    minimum: float | None = None  # a numeric column's range, inclusive
    maximum: float | None = None
    pattern: str | None = None  # a string column's values match this regular expression, whole


@dataclass(frozen=True, slots=True)
class FactShape:
    """The parts a fact dataset's grain is made of."""

    period: str  # the column that holds the start of the row's period
    keys: tuple[str, ...]  # the key columns a grain may use
    required_keys: tuple[str, ...]  # the ones every grain uses


@dataclass(frozen=True, slots=True)
class DatasetContract:
    name: str
    version: int
    description: str
    columns: tuple[Column, ...]
    key: tuple[str, ...] = ()  # business key of a master dataset; unique per upload
    fact: FactShape | None = None
    ordered: tuple[tuple[str, str], ...] = ()  # (earlier, later) date columns: later >= earlier when both set
    references: tuple[str, ...] = ()  # columns of a master dataset that hold the codes of another one
    places: tuple[str, str] | None = None  # (state, municipality code) columns: the code is in the state when both set
    _by_name: dict[str, Column] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_by_name", {column.name: column for column in self.columns})

    def column(self, name: str) -> Column:
        return self._by_name[name]

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(self._by_name)


@dataclass(frozen=True, slots=True)
class Grain:
    """What one row of a fact dataset is: the keys it carries and the bucket of its period.

    For example item × location × week is `Grain(frozenset({"item_code", "location_code"}), "week")`.
    """

    keys: frozenset[str]
    bucket: Bucket

    def check(self, contract: DatasetContract) -> None:
        """Raise InvalidGrain unless this grain fits the fact dataset."""
        if contract.fact is None:
            raise InvalidGrain(f"{contract.name} is not a fact dataset; it has a key, not a grain")
        unknown = self.keys - set(contract.fact.keys)
        if unknown:
            raise InvalidGrain(f"{contract.name} has no grain key {sorted(unknown)}")
        absent = set(contract.fact.required_keys) - self.keys
        if absent:
            raise InvalidGrain(f"a {contract.name} grain needs {sorted(absent)}")
        if self.bucket not in BUCKETS:
            raise InvalidGrain(f"bucket is one of {BUCKETS}")


def _code(name: str, description: str, *, required: bool = True) -> Column:
    return Column(name, "string", required, description, code=True)


def _text(name: str, description: str, *, required: bool = True) -> Column:
    return Column(name, "string", required, description)


_ATTRIBUTES = _text("attributes", "A JSON object of further attributes; checked when loaded", required=False)

ITEMS = DatasetContract(
    "items",
    1,
    "Sellable items (SKUs).",
    (
        _code("item_code", "The item's code in the source system"),
        _text("description", "Name or description"),
        _code("uom", "Unit of measure of quantities, for example UN, CX, KG"),
        Column("unit_cost", "float64", False, "Cost of one unit, in the tenant's currency", minimum=0),
        Column("unit_price", "float64", False, "List price of one unit, in the tenant's currency", minimum=0),
        Column("lifecycle_status", "string", True, "Whether the item is still sold", ("active", "discontinued")),
        Column("launch_date", "date", False, "First day the item is sold"),
        Column("end_date", "date", False, "Last day the item is sold"),
        _ATTRIBUTES,
    ),
    key=("item_code",),
    ordered=(("launch_date", "end_date"),),
)
LOCATIONS = DatasetContract(
    "locations",
    1,
    "Where demand is fulfilled or stock is held.",
    (
        _code("location_code", "The location's code in the source system"),
        _text("name", "Name"),
        Column("location_type", "string", True, "Kind of location", ("plant", "dc", "store", "virtual")),
        _text("region", "Region", required=False),
        _ATTRIBUTES,
        Column("state", "string", False, "Brazilian state (UF), for its state holidays", STATES),
        Column(
            "municipality_code",
            "string",
            False,
            "IBGE code of the municipality, 7 digits, for its municipal holidays",
            pattern=MUNICIPALITY_CODE,
        ),
    ),
    key=("location_code",),
    places=("state", "municipality_code"),
)
CUSTOMERS = DatasetContract(
    "customers",
    1,
    "Customers, for tenants that forecast by customer.",
    (
        _code("customer_code", "The customer's code in the source system"),
        _text("name", "Name"),
        _text("segment", "Segment", required=False),
        _text("region", "Region", required=False),
        _ATTRIBUTES,
    ),
    key=("customer_code",),
)
CHANNELS = DatasetContract(
    "channels",
    1,
    "Sales channels.",
    (_code("channel_code", "The channel's code"), _text("name", "Name"), _ATTRIBUTES),
    key=("channel_code",),
)
ITEM_LOCATIONS = DatasetContract(
    "item_locations",
    1,
    "How an item is replenished at a location.",
    (
        _code("item_code", "Item"),
        _code("location_code", "Location"),
        Column("lead_time_days", "float64", False, "Days from an order to its receipt", minimum=0, maximum=MAX_DAYS),
        Column(
            "lead_time_deviation_days",
            "float64",
            False,
            "Standard deviation of the lead time, in days",
            minimum=0,
            maximum=MAX_DAYS,
        ),
        Column("review_days", "float64", False, "Days between two orders", minimum=0, maximum=MAX_DAYS),
        Column("minimum_order_quantity", "float64", False, "Smallest quantity of an order", minimum=0),
        Column(
            "lot_multiple", "float64", False, "An order is a whole number of lots of this quantity", minimum=MIN_LOT
        ),
        _code(
            "source_location_code",
            "The location that supplies the item, where it is not the supply network's; its own code for a supplier",
            required=False,
        ),
    ),
    key=("item_code", "location_code"),
    references=("item_code", "location_code"),
)
UNIT_CONVERSIONS = DatasetContract(
    "unit_conversions",
    1,
    "How much of one unit makes another, by item.",
    (
        _code("item_code", "Item"),
        _code("from_uom", "Unit of measure, for example PAL"),
        _code("to_uom", "The other unit, for example UN"),
        Column(
            "factor",
            "float64",
            True,
            "How many `to_uom` one `from_uom` is, for example 480",
            minimum=MIN_FACTOR,
            maximum=MAX_FACTOR,
        ),
    ),
    key=("item_code", "from_uom", "to_uom"),
    references=("item_code",),
)
_HIERARCHY = Column("hierarchy", "string", True, "Which hierarchy", HIERARCHIES)
HIERARCHY_LEVELS = DatasetContract(
    "hierarchy_levels",
    1,
    "The levels of each hierarchy, 1 (the item, location, customer or channel itself) to 8.",
    (
        _HIERARCHY,
        Column("level", "int64", True, "1 is the leaf level", minimum=1, maximum=MAX_LEVELS),
        _text("level_name", "Name of the level, for example brand"),
    ),
    key=("hierarchy", "level"),
)
HIERARCHY_NODES = DatasetContract(
    "hierarchy_nodes",
    1,
    "The nodes above the leaves; each has a parent one level up, except at the top level.",
    (
        _HIERARCHY,
        Column("level", "int64", True, "2 to 8", minimum=2, maximum=MAX_LEVELS),
        _code("node_code", "The node's code, unique within the hierarchy"),
        _text("node_name", "Name"),
        _code("parent_code", "The node one level up; empty at the top level", required=False),
    ),
    key=("hierarchy", "node_code"),
)
HIERARCHY_LEAVES = DatasetContract(
    "hierarchy_leaves",
    1,
    "Which level-2 node each item, location, customer or channel belongs to.",
    (
        _HIERARCHY,
        _code("member_code", "The item, location, customer or channel code"),
        _code("node_code", "Its level-2 node"),
    ),
    key=("hierarchy", "member_code"),
)
DEMAND_HISTORY = DatasetContract(
    "demand_history",
    1,
    "Demand per period at a declared grain. A period with no row is missing, never zero.",
    (
        Column("period_start", "date", True, "First day of the period"),
        _code("item_code", "Item; in every grain", required=False),
        _code("location_code", "Location, when the grain has it", required=False),
        _code("customer_code", "Customer, when the grain has it", required=False),
        _code("channel_code", "Channel, when the grain has it", required=False),
        Column("demand_type", "string", False, "Which signal is demand, when the grain has it", DEMAND_TYPES),
        Column("quantity", "float64", False, "Recorded quantity in the item's unit; null only when missing"),
        Column("value", "float64", False, "Recorded value in the tenant's currency; null when missing"),
        Column(
            "observation_state", "string", True, "observed, censored (by a stockout) or missing", OBSERVATION_STATES
        ),
    ),
    fact=FactShape(
        "period_start",
        ("item_code", "location_code", "customer_code", "channel_code", "demand_type"),
        ("item_code",),
    ),
)
INVENTORY_SNAPSHOT = DatasetContract(
    "inventory_snapshot",
    1,
    "Stock of an item at a location at the start of a period.",
    (
        Column("snapshot_date", "date", True, "Day of the balance: the first day of the period"),
        _code("item_code", "Item"),
        _code("location_code", "Location"),
        Column("on_hand", "float64", True, "Physical stock"),
        Column("in_transit", "float64", False, "On its way to the location"),
        Column("allocated", "float64", False, "Reserved for orders"),
        Column("blocked", "float64", False, "Held, for example by quality"),
        Column(
            "on_order",
            "float64",
            False,
            "Ordered from suppliers or from another location, neither received nor in transit",
        ),
    ),
    fact=FactShape("snapshot_date", ("item_code", "location_code"), ("item_code", "location_code")),
)

MASTER_DATASETS = (
    ITEMS,
    LOCATIONS,
    CUSTOMERS,
    CHANNELS,
    ITEM_LOCATIONS,
    UNIT_CONVERSIONS,
    HIERARCHY_LEVELS,
    HIERARCHY_NODES,
    HIERARCHY_LEAVES,
)
FACT_DATASETS = (DEMAND_HISTORY, INVENTORY_SNAPSHOT)
CONTRACTS: dict[str, DatasetContract] = {contract.name: contract for contract in (*MASTER_DATASETS, *FACT_DATASETS)}
