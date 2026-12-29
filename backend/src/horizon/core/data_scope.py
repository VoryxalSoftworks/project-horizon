"""A member's data scope: the part of the planning data they may see and edit (issue #562, 08-multi-tenancy-and-security
§3). Pure, but for the scope bound to the work in progress.

It names nodes of up to four hierarchies. Within a hierarchy any of its nodes counts, and across hierarchies all must
hold: "region South and channel Retail". A member without one sees the whole tenant.

A module's queries of the serving store get the scope as conditions, `conditions()`. While a scope is bound, the store's
client refuses a query that does not have them (`check_limited`), so a read that forgot the scope fails instead of
answering too much.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import quote
from uuid import UUID

from horizon.core.errors import HorizonError

MAX_LEVEL = 8  # of a hierarchy (01-domain-model §5)
MAX_CODES = 200  # in one hierarchy
# Codes travel to ClickHouse in the address of a request, beside those of its filters: room for 65,536 characters.
MAX_ENCODED = 10_000


class Dimension(StrEnum):
    PRODUCT = "product"
    LOCATION = "location"
    CUSTOMER = "customer"
    CHANNEL = "channel"


# The columns of the serving store with the members of each hierarchy.
MEMBER = {
    Dimension.PRODUCT: "item_code",
    Dimension.LOCATION: "location_code",
    Dimension.CUSTOMER: "customer_code",
    Dimension.CHANNEL: "channel_code",
}


class InvalidDataScope(HorizonError):
    """The scope names no node, a hierarchy twice, a level that no hierarchy has, or too many codes."""

    code = "invalid_data_scope"
    status = 422
    title = "Invalid data scope"


@dataclass(frozen=True, slots=True)
class Limit:
    """Any of these nodes of a hierarchy. Level 1 is its members: items, locations, customers or channels."""

    hierarchy: Dimension
    level: int
    codes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DataScope:
    id: UUID  # of the row that has it: a change makes another
    limits: tuple[Limit, ...]

    def __post_init__(self) -> None:
        if not self.limits:
            raise InvalidDataScope("name at least one node: a member without a scope sees everything")
        if len({one.hierarchy for one in self.limits}) != len(self.limits):
            raise InvalidDataScope("name each hierarchy once, with nodes of one level")
        for one in self.limits:
            if not 1 <= one.level <= MAX_LEVEL:
                raise InvalidDataScope(f"a level is from 1 to {MAX_LEVEL}")
            if not 1 <= len(one.codes) <= MAX_CODES or len(set(one.codes)) != len(one.codes) or "" in one.codes:
                raise InvalidDataScope(f"name from 1 to {MAX_CODES} codes in a hierarchy, each once")
        if sum(len(quote(code, safe="")) + 9 for one in self.limits for code in one.codes) > MAX_ENCODED:
            raise InvalidDataScope("the scope names too many codes: choose nodes higher up")

    @property
    def above_members(self) -> tuple[Dimension, ...]:
        """The hierarchies of which a version is needed to know the scope's members."""
        return tuple(one.hierarchy for one in self.limits if one.level > 1)

    def limit_of(self, hierarchy: Dimension) -> Limit | None:
        return next((one for one in self.limits if one.hierarchy is hierarchy), None)


def limits_to_json(limits: tuple[Limit, ...]) -> list[dict[str, object]]:
    """As a table keeps them."""
    return [{"hierarchy": one.hierarchy.value, "level": one.level, "codes": list(one.codes)} for one in limits]


def limits_from_json(stored: list[dict[str, Any]]) -> tuple[Limit, ...]:
    return tuple(Limit(Dimension(one["hierarchy"]), one["level"], tuple(one["codes"])) for one in stored)


type Param = str | int | UUID | tuple[str, ...]


def _name(one: Limit) -> str:
    return f"scope_{one.hierarchy.value}"


def conditions[P](
    scope: DataScope | None,
    versions: Mapping[Dimension, UUID],
    params: dict[str, P | Param],
    *,
    table: str = "",
    stock: bool = False,
) -> list[str]:
    """What a row of the serving store has to pass to be inside the scope, and its parameters added to `params`. None
    for a caller without one. `versions` has the hierarchy versions to read the nodes of; a hierarchy without one there
    matches nothing. `table` is the alias of the table with the members' codes, when the query joins others.
    `stock` is for a table of item-locations: it cannot
    say which customer or channel a quantity is for, so a scope with either sees none of it."""
    if scope is None:
        return []
    where = []
    # The store's row policy keeps the reader to its tenant; a query that names the tenant does so at every table.
    own = "tenant_id = {tenant:UUID} AND " if "tenant" in params else ""
    for one in scope.limits:
        name, member = _name(one), f"{table}.{MEMBER[one.hierarchy]}" if table else MEMBER[one.hierarchy]
        params[name] = one.codes
        if stock and one.hierarchy in (Dimension.CUSTOMER, Dimension.CHANNEL):
            where.append(f"empty({{{name}:Array(String)}})")  # never: a limit has at least one code
            continue
        if one.level == 1:
            where.append(f"{member} IN {{{name}:Array(String)}}")
            continue
        version = versions.get(one.hierarchy)
        params[f"{name}_level"] = one.level - 1
        params[f"{name}_version"] = version if version is not None else UUID(int=0)  # no version has this id
        where.append(
            f"{member} IN (SELECT member_code FROM hierarchy_members "  # noqa: S608 - fixed pieces
            f"WHERE {own}hierarchy_version_id = {{{name}_version:UUID}} "
            f"AND nodes[{{{name}_level:UInt8}}] IN {{{name}:Array(String)}})"
        )
    return where


# Finds the newest version of the hierarchies that a scope needs, once the serving store has them.
type FindVersions = Callable[[], Awaitable[Mapping[Dimension, UUID]]]

_current: ContextVar[DataScope | None] = ContextVar("data_scope", default=None)
_newest: ContextVar[FindVersions | None] = ContextVar("data_scope_versions", default=None)


def current_scope() -> DataScope | None:
    """The scope of the caller that the work in progress is for; None: the whole tenant."""
    return _current.get()


@contextmanager
def use_scope(scope: DataScope | None, newest: FindVersions | None = None) -> Iterator[None]:
    """Bind the caller's scope for the duration of the block. `newest` serves the reads that are of no plan."""
    token, versions = _current.set(scope), _newest.set(newest)
    try:
        yield
    finally:
        _newest.reset(versions)
        _current.reset(token)


def own_part[K: str, P](
    versions: Mapping[K, UUID], params: dict[str, P | Param], *, table: str = "", stock: bool = False
) -> list[str]:
    """`conditions` of the bound scope, by the hierarchy versions given: those that a plan was made with."""
    found = {Dimension(name): id_ for name, id_ in versions.items()}
    return conditions(_current.get(), found, params, table=table, stock=stock)


async def own_part_now[P](params: dict[str, P | Param], *, stock: bool = False) -> str:
    """The same by the newest hierarchy versions, for what is of no plan, as the end of a query's conditions."""
    found = conditions(_current.get(), await newest_versions(), params, stock=stock)
    return "".join(f" AND {one}" for one in found)


async def newest_versions() -> Mapping[Dimension, UUID]:
    """The hierarchy versions that the bound scope is read by for what is of no plan: a run, or stock. The newest;
    none for a scope that needs none."""
    scope = _current.get()
    if scope is None or not scope.above_members:
        return {}
    find = _newest.get()
    if find is None:
        raise ScopeMissing("no way to find the hierarchy versions of the caller's data scope")
    return await find()


@contextmanager
def no_codes() -> Iterator[None]:
    """For a query whose answer has nothing of any item, location, customer or channel, such as the day of the newest
    balances: it has no conditions to keep, and is not checked for them."""
    token = _current.set(None)
    try:
        yield
    finally:
        _current.reset(token)


class ScopeMissing(RuntimeError):
    """A query for a limited caller does not have the caller's scope: a fault of the code, never the caller's."""


def check_limited(sql: str, params: Mapping[str, object]) -> None:
    """Raise `ScopeMissing` when a scope is bound and the query lacks any of its conditions."""
    scope = _current.get()
    if scope is None:
        return
    for one in scope.limits:
        name = _name(one)
        if f"{{{name}:Array(String)}}" not in sql or params.get(name) != one.codes:
            raise ScopeMissing(f"the query does not keep to the caller's data scope ({one.hierarchy.value})")
