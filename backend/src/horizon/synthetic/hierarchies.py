"""Master data, the four hierarchies and the series that cross them.

Every text value comes from a fixed vocabulary or a code pattern that starts with a letter, so no
exported cell can be read as a spreadsheet formula.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import numpy.typing as npt

# Leaf level first. The product hierarchy uses all 8 levels the MVP allows (01-domain-model §5).
LEVELS: dict[str, tuple[str, ...]] = {
    "product": ("sku", "product_line", "brand", "subcategory", "category", "department", "division", "business_unit"),
    "location": ("location", "city", "state", "region"),
    "customer": ("customer", "customer_group", "segment"),
    "channel": ("channel", "channel_type"),
}
_PRODUCT_FANOUT = (6, 3, 2, 3, 2, 2, 2)  # children per parent, from sku upwards
_PRODUCT_LABELS = ("Linha", "Marca", "Subcategoria", "Categoria", "Departamento", "Divisao", "Unidade")
_PRODUCT_PREFIXES = ("PL", "BR", "SC", "CA", "DP", "DV", "BU")
_PRODUCT_WORDS = (
    "Arroz",
    "Feijao",
    "Cafe",
    "Acucar",
    "Oleo",
    "Biscoito",
    "Macarrao",
    "Leite",
    "Suco",
    "Detergente",
    "Sabao",
    "Amaciante",
    "Shampoo",
    "Creme dental",
    "Papel toalha",
)
_PRODUCT_VARIANTS = ("Tradicional", "Integral", "Premium", "Light", "Extra", "Classico", "Zero")
_PRODUCT_SIZES = ("200g", "500g", "1kg", "2kg", "5kg", "500ml", "1L", "2L", "Pacote 12un")
_UOMS = ("UN", "CX", "KG", "PCT")

# (state, name, region) in rough order of market size, so small tenants stay in the south-east.
STATES: tuple[tuple[str, str, str], ...] = (
    ("SP", "Sao Paulo", "SE"),
    ("MG", "Minas Gerais", "SE"),
    ("RJ", "Rio de Janeiro", "SE"),
    ("PR", "Parana", "S"),
    ("RS", "Rio Grande do Sul", "S"),
    ("SC", "Santa Catarina", "S"),
    ("BA", "Bahia", "NE"),
    ("GO", "Goias", "CO"),
    ("PE", "Pernambuco", "NE"),
    ("CE", "Ceara", "NE"),
    ("DF", "Distrito Federal", "CO"),
    ("ES", "Espirito Santo", "SE"),
    ("PA", "Para", "N"),
    ("AM", "Amazonas", "N"),
    ("MT", "Mato Grosso", "CO"),
    ("MS", "Mato Grosso do Sul", "CO"),
)
REGIONS = {"SE": "Sudeste", "S": "Sul", "NE": "Nordeste", "CO": "Centro-Oeste", "N": "Norte"}
SEGMENTS: tuple[tuple[str, str], ...] = (
    ("SUP", "Supermercados"),
    ("FAR", "Farmacias"),
    ("ATA", "Atacadistas"),
    ("DIS", "Distribuidores"),
    ("VAR", "Varejo especializado"),
)
# (code, name, channel type code, channel type name)
CHANNELS: tuple[tuple[str, str, str, str], ...] = (
    ("VAREJO", "Varejo", "IND", "Indireto"),
    ("ATACADO", "Atacado", "IND", "Indireto"),
    ("ECOM", "E-commerce", "DIR", "Direto"),
)
_COMBOS_PER_ITEM = 6
_LAUNCHED_SHARE = 0.10  # items launched during the history
_DISCONTINUED_SHARE = 0.05  # items that stop before its end
_MIN_LIFE = 8  # periods


@dataclass(frozen=True, slots=True)
class Node:
    hierarchy: str
    level: int  # 1 is the leaf level
    level_name: str
    code: str
    name: str
    parent_code: str | None


@dataclass(frozen=True, slots=True)
class Items:
    codes: tuple[str, ...]
    descriptions: tuple[str, ...]
    uoms: tuple[str, ...]
    parent_codes: tuple[str, ...]  # product line
    unit_price: npt.NDArray[np.float64]
    unit_cost: npt.NDArray[np.float64]
    launch_index: npt.NDArray[np.int64]  # first active period
    end_index: npt.NDArray[np.int64]  # first period after the item stops; n_periods if still active


@dataclass(frozen=True, slots=True)
class Locations:
    codes: tuple[str, ...]
    names: tuple[str, ...]
    types: tuple[str, ...]
    parent_codes: tuple[str, ...]  # city
    cities: tuple[str, ...]  # city name, for the ERP branch table
    states: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Customers:
    codes: tuple[str, ...]
    names: tuple[str, ...]
    parent_codes: tuple[str, ...]  # customer group
    states: tuple[str, ...]
    segments: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MasterData:
    items: Items
    locations: Locations
    customers: Customers
    channels: tuple[str, ...]
    nodes: tuple[Node, ...]  # every non-leaf hierarchy node, plus the channel leaves' parents
    # One entry per series: indexes into items, locations, customers and channels.
    series_item: npt.NDArray[np.int64]
    series_location: npt.NDArray[np.int64]
    series_customer: npt.NDArray[np.int64]
    series_channel: npt.NDArray[np.int64]
    # Codes as object arrays, built once so each block can index them without copying the tuples.
    item_codes: npt.NDArray[np.object_]
    location_codes: npt.NDArray[np.object_]
    customer_codes: npt.NDArray[np.object_]
    channel_codes: npt.NDArray[np.object_]
    # True for the first series of each item × location: the block holding it writes the pair's inventory.
    pair_owner: npt.NDArray[np.bool_]


def master_rng(seed: int) -> np.random.Generator:
    """The stream for master data, independent of the demand streams."""
    return np.random.default_rng(np.random.SeedSequence(seed, spawn_key=(0,)))


def entity_counts(series: int) -> tuple[int, int, int, int]:
    """(items, locations, customers, channels) for a number of series."""
    locations = min(40, max(3, series // 2_000))
    customers = min(400, max(5, series // 200))
    channels = len(CHANNELS)
    per_item = min(_COMBOS_PER_ITEM, locations * customers * channels)
    return math.ceil(series / per_item), locations, customers, channels


def build_master_data(series: int, n_periods: int, seed: int) -> MasterData:
    rng = master_rng(seed)
    n_items, n_locations, n_customers, n_channels = entity_counts(series)
    nodes: list[Node] = []
    items = _items(rng, n_items, n_periods, nodes)
    locations = _locations(n_locations, nodes)
    customers = _customers(n_customers, nodes)
    for type_code, type_name in dict((c[2], c[3]) for c in CHANNELS).items():
        nodes.append(Node("channel", 2, "channel_type", type_code, type_name, None))

    combos = n_locations * n_customers * n_channels
    per_item = min(_COMBOS_PER_ITEM, combos)
    stride = max(1, combos // per_item)
    while math.gcd(stride, combos) != 1:
        stride += 1
    offsets = rng.integers(0, combos, size=n_items)
    index = np.arange(series, dtype=np.int64)
    item = index // per_item
    combo = ((index % per_item) * stride + offsets[item]) % combos
    location, rest = np.divmod(combo, n_customers * n_channels)
    customer, channel = np.divmod(rest, n_channels)
    pair_owner = np.zeros(series, dtype=np.bool_)
    pair_owner[np.unique(item * n_locations + location, return_index=True)[1]] = True
    return MasterData(
        items=items,
        locations=locations,
        customers=customers,
        channels=tuple(c[0] for c in CHANNELS),
        nodes=tuple(nodes),
        series_item=item,
        series_location=location.astype(np.int64),
        series_customer=customer.astype(np.int64),
        series_channel=channel.astype(np.int64),
        item_codes=np.array(items.codes, dtype=object),
        location_codes=np.array(locations.codes, dtype=object),
        customer_codes=np.array(customers.codes, dtype=object),
        channel_codes=np.array([c[0] for c in CHANNELS], dtype=object),
        pair_owner=pair_owner,
    )


def _items(rng: np.random.Generator, n_items: int, n_periods: int, nodes: list[Node]) -> Items:
    width = len(str(n_items))
    codes = tuple(f"SKU{n + 1:0{width}d}" for n in range(n_items))
    words = rng.integers(0, len(_PRODUCT_WORDS), n_items)
    variants = rng.integers(0, len(_PRODUCT_VARIANTS), n_items)
    sizes = rng.integers(0, len(_PRODUCT_SIZES), n_items)
    uoms = rng.integers(0, len(_UOMS), n_items)
    price = np.maximum(0.5, np.round(rng.lognormal(math.log(12.0), 0.8, n_items), 2))
    cost = np.round(price * rng.uniform(0.45, 0.8, n_items), 2)

    launched = rng.random(n_items) < _LAUNCHED_SHARE
    launch_at = rng.integers(1, max(2, n_periods - _MIN_LIFE), n_items)
    launch = np.where(launched, launch_at, 0).astype(np.int64)
    discontinued = rng.random(n_items) < _DISCONTINUED_SHARE
    end_at = launch + _MIN_LIFE + rng.integers(0, max(1, n_periods), n_items)
    end = np.where(discontinued & (end_at < n_periods), end_at, n_periods).astype(np.int64)

    # Balanced tree built bottom-up: node j of level k has parent j // _PRODUCT_FANOUT[k - 1] on level k + 1.
    counts = [n_items]
    for fan in _PRODUCT_FANOUT:
        counts.append(math.ceil(counts[-1] / fan))
    top = len(LEVELS["product"])
    for level in range(2, top + 1):
        prefix, label = _PRODUCT_PREFIXES[level - 2], _PRODUCT_LABELS[level - 2]
        for j in range(counts[level - 1]):
            parent = None
            if level < top:
                parent = f"{_PRODUCT_PREFIXES[level - 1]}{j // _PRODUCT_FANOUT[level - 1] + 1:04d}"
            nodes.append(
                Node(
                    "product",
                    level,
                    LEVELS["product"][level - 1],
                    f"{prefix}{j + 1:04d}",
                    f"{label} {j + 1:04d}",
                    parent,
                )
            )
    parents = [f"{_PRODUCT_PREFIXES[0]}{i // _PRODUCT_FANOUT[0] + 1:04d}" for i in range(n_items)]
    return Items(
        codes=codes,
        descriptions=tuple(
            f"{_PRODUCT_WORDS[w]} {_PRODUCT_VARIANTS[v]} {_PRODUCT_SIZES[s]}"
            for w, v, s in zip(words, variants, sizes, strict=True)
        ),
        uoms=tuple(_UOMS[u] for u in uoms),
        parent_codes=tuple(parents),
        unit_price=price,
        unit_cost=cost,
        launch_index=launch,
        end_index=end,
    )


def _locations(n_locations: int, nodes: list[Node]) -> Locations:
    n_cities = math.ceil(n_locations / 2)
    city_state = [STATES[j % len(STATES)] for j in range(n_cities)]
    for j, (state, _, _) in enumerate(city_state):
        nodes.append(Node("location", 2, "city", f"CI{j + 1:03d}", f"Cidade {j + 1:03d}", state))
    used_states = list(dict.fromkeys(city_state))
    for state, name, region in used_states:
        nodes.append(Node("location", 3, "state", state, name, region))
    for region in dict.fromkeys(region for _, _, region in used_states):
        nodes.append(Node("location", 4, "region", region, REGIONS[region], None))
    city_of = [n // 2 for n in range(n_locations)]
    return Locations(
        codes=tuple(f"L{n + 1:03d}" for n in range(n_locations)),
        names=tuple(("Fabrica" if n == 0 else "CD") + f" {n + 1:03d}" for n in range(n_locations)),
        types=tuple("plant" if n == 0 else "dc" for n in range(n_locations)),
        parent_codes=tuple(f"CI{c + 1:03d}" for c in city_of),
        cities=tuple(f"Cidade {c + 1:03d}" for c in city_of),
        states=tuple(city_state[c][0] for c in city_of),
    )


def _customers(n_customers: int, nodes: list[Node]) -> Customers:
    n_groups = math.ceil(n_customers / 5)
    for j in range(n_groups):
        nodes.append(
            Node(
                "customer", 2, "customer_group", f"GR{j + 1:03d}", f"Grupo {j + 1:03d}", SEGMENTS[j % len(SEGMENTS)][0]
            )
        )
    for code, name in SEGMENTS[: min(n_groups, len(SEGMENTS))]:
        nodes.append(Node("customer", 3, "segment", code, name, None))
    group_of = [n // 5 for n in range(n_customers)]
    return Customers(
        codes=tuple(f"C{n + 1:06d}" for n in range(n_customers)),
        names=tuple(f"Cliente {n + 1:06d}" for n in range(n_customers)),
        parent_codes=tuple(f"GR{g + 1:03d}" for g in group_of),
        states=tuple(STATES[n % len(STATES)][0] for n in range(n_customers)),
        segments=tuple(SEGMENTS[g % len(SEGMENTS)][0] for g in group_of),
    )
