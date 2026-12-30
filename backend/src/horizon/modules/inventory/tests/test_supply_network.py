"""Which location supplies which (issue #127, 06-inventory-optimization §6)."""

from __future__ import annotations

import pytest

from horizon.modules.inventory.domain.errors import InvalidSupplyNetwork
from horizon.modules.inventory.domain.supply_network import MAX_LEVELS, Limit, SuppliedLocation, check_network


def network(**source: str | None) -> list[SuppliedLocation]:
    return [SuppliedLocation(code, above) for code, above in source.items()]


def test_a_network_of_three_levels() -> None:
    check_network(network(S1="NORTH", S2="NORTH", S3="NATIONAL", NORTH="NATIONAL", NATIONAL=None, ALONE=None))
    check_network([])


@pytest.mark.parametrize(
    ("given", "named"),
    [(network(A="A"), "A"), (network(A="B", B="A", C="A"), "A, B"), (network(C="A", A="B", B="D", D="A"), "A, B, D")],
)
def test_a_cycle_is_refused(given: list[SuppliedLocation], named: str) -> None:
    with pytest.raises(InvalidSupplyNetwork, match=f"supply each other: {named}$"):
        check_network(given)


def test_more_than_five_levels_are_refused() -> None:
    line = {f"L{depth}": f"L{depth - 1}" if depth else None for depth in range(MAX_LEVELS + 1)}
    for order in (list(line), list(reversed(line))):
        with pytest.raises(InvalidSupplyNetwork, match="at most 5 levels, and these are below: L5"):
            check_network(network(**{code: line[code] for code in order}))
        check_network(network(**{code: line[code] for code in order if code != "L5"}))


def test_a_location_has_one_source() -> None:
    with pytest.raises(InvalidSupplyNetwork, match="given once: S"):
        check_network([*network(A=None, B=None, S="A"), SuppliedLocation("S", "B")])
    with pytest.raises(InvalidSupplyNetwork, match="of the network too: B"):
        check_network(network(A="B"))
    with pytest.raises(InvalidSupplyNetwork, match="with a source: A"):
        check_network([SuppliedLocation("A", supply_limit=Limit(10, 7))])


def test_a_refusal_names_ten_codes_at_most() -> None:
    with pytest.raises(InvalidSupplyNetwork, match="X09 and 5 more"):
        check_network(network(**{f"S{number:02}": f"X{number:02}" for number in range(15)}))
