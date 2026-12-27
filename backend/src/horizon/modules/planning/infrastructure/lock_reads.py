"""Which locks cover a series, in ClickHouse (issue #506, 05-planning-engine §5.6). Fixed pieces of SQL: codes and bits
travel as parameters."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from horizon.core.clickhouse import Value
from horizon.modules.planning.domain.grid import Hierarchy
from horizon.modules.planning.domain.locks import Locks, Lookup

MEMBER = {
    Hierarchy.PRODUCT: "item_code",
    Hierarchy.LOCATION: "location_code",
    Hierarchy.CUSTOMER: "customer_code",
    Hierarchy.CHANNEL: "channel_code",
}


@dataclass(frozen=True, slots=True)
class Held:
    """Locks, with those that hold each of the periods that a query reads."""

    locks: Locks
    at: tuple[int, ...]


def covering(locks: Locks, versions: Mapping[Hierarchy, UUID], params: dict[str, Value]) -> tuple[str, str]:
    """The joins that a query of series needs, and the locks that cover a series, as a number with a bit for each."""
    passed, joins = [], ""
    above: dict[Hierarchy, list[str]] = defaultdict(list)
    for place, (level, lookup) in enumerate(locks.levels.items()):
        if level.level == 1:
            passed.append(_look(lookup, f"lock{place}", MEMBER[level.hierarchy], params))
        else:
            params[f"lock{place}_level"] = level.level - 1
            node = f"nodes[{{lock{place}_level:UInt8}}]"
            above[level.hierarchy].append(_look(lookup, f"lock{place}", node, params))
    for hierarchy, looks in above.items():
        name = f"locks_{hierarchy.value}"
        params |= {f"{name}_version": versions[hierarchy], f"{name}_outside": locks.outside(hierarchy)}
        joins += (
            f" ANY LEFT JOIN (SELECT member_code AS {name}_member, {_all(looks)} AS {name}_bits "  # noqa: S608 - fixed pieces
            f"FROM hierarchy_members WHERE hierarchy_version_id = {{{name}_version:UUID}}) AS {name} "
            f"ON {name}_member = {MEMBER[hierarchy]}"
        )
        # No code is empty: the empty one is a member that the version does not have.
        passed.append(f"if({name}_member = '', {{{name}_outside:UInt256}}, {name}_bits)")
    if locks.demand_types is not None:
        passed.append(_look(locks.demand_types, "lock_types", "toString(demand_type)", params))
    if not passed:  # each of them is of the whole plan
        params["lock_all"] = (1 << len(locks.periods)) - 1
        passed.append("{lock_all:UInt256}")
    return joins, _all(passed)


def _look(lookup: Lookup, name: str, code: str, params: dict[str, Value]) -> str:
    params |= {
        f"{name}_codes": lookup.codes,
        f"{name}_places": [place + 1 for place in lookup.places],
        f"{name}_bits": lookup.bits,
    }
    place = f"transform({code}, {{{name}_codes:Array(String)}}, {{{name}_places:Array(UInt32)}}, toUInt32(1))"
    return f"{{{name}_bits:Array(UInt256)}}[{place}]"


def _all(passed: list[str]) -> str:
    """The locks that are in every one of these numbers."""
    found = passed[0]
    for one in passed[1:]:
        found = f"bitAnd({found}, {one})"
    return found
