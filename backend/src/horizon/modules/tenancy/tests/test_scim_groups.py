"""Reading the requests about SCIM groups, and what they mean for somebody (issue #591)."""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest

from horizon.modules.tenancy.domain.errors import ScimInvalid
from horizon.modules.tenancy.domain.scim import PATCH
from horizon.modules.tenancy.domain.scim_filter import GROUP
from horizon.modules.tenancy.domain.scim_groups import (
    MAX_OPERATIONS,
    Decision,
    Edit,
    Mapped,
    created,
    decide,
    patched,
    replaced,
)

ANA, BIA, CAIO = (UUID(int=each) for each in (1, 2, 3))


def patch(*operations: dict[str, Any]) -> Edit:
    return patched({"schemas": [PATCH], "Operations": list(operations)})


def people(*members: UUID) -> list[dict[str, Any]]:
    return [{"value": str(each), "display": "synthetic"} for each in members]


def test_operations_are_made_in_their_order() -> None:
    add, gone = {"op": "Add", "path": "members"}, {"op": "remove", "path": f'members[value eq "{ANA}"]'}
    edit = patch({**add, "value": people(ANA, BIA)}, gone)
    assert (list(edit.added), edit.removed, edit.replaces) == ([BIA], {ANA}, False)
    edit = patch(gone, {**add, "value": people(ANA)})
    assert (list(edit.added), edit.removed) == ([ANA], set())
    edit = patch({**add, "value": people(ANA)}, {"op": "replace", "path": "members", "value": people(BIA)})
    assert (list(edit.added), edit.removed, edit.replaces) == ([BIA], set(), True)
    edit = patch({"op": "replace", "path": "members", "value": people(BIA)}, {**add, "value": people(CAIO)})
    assert (list(edit.added), edit.replaces) == ([BIA, CAIO], True)


def test_who_goes_is_named_in_the_value_or_in_the_path_or_is_everybody() -> None:
    assert patch({"op": "Remove", "path": "members", "value": people(ANA)}).removed == {ANA}
    assert patch({"op": "remove", "path": f'members[value eq "{ANA}"]'}).removed == {ANA}
    nobody = patch({"op": "remove", "path": "members", "value": []})
    assert (nobody.removed, nobody.replaces) == (set(), False)
    everybody = patch({"op": "remove", "path": "members"})
    assert (everybody.replaces, everybody.added) == (True, {})


def test_names_come_with_a_path_or_in_an_object() -> None:
    assert patch({"op": "Replace", "path": "displayName", "value": "New"}).names == {"displayname": "New"}
    assert patch({"op": "replace", "path": f"{GROUP}:displayName", "value": "New"}).names == {"displayname": "New"}
    okta = patch({"op": "replace", "value": {"id": "ignored", "displayName": "New"}})
    assert (okta.names, okta.replaces) == ({"displayname": "New"}, False)
    assert patch({"op": "remove", "path": "externalId"}).names == {"externalid": None}


def test_what_a_replacement_leaves_out_stays() -> None:
    edit = replaced({"displayName": "Planners"})
    assert (edit.names, edit.replaces) == ({"displayname": "Planners"}, False)
    assert replaced({"displayName": "Planners", "members": []}).replaces


def test_a_group_as_a_member_is_counted_and_not_added() -> None:
    edit = created({"displayName": "P", "members": [{"value": str(BIA), "type": "Group"}, *people(ANA)]})
    assert (list(edit.added), edit.nested) == ([ANA], 1)


@pytest.mark.parametrize(
    ("operation", "kind"),
    [
        ({"op": "move", "path": "members"}, "invalidSyntax"),
        ({"op": "remove"}, "noTarget"),
        ({"op": "remove", "path": "displayName"}, "mutability"),
        ({"op": "replace", "path": "displayName", "value": ""}, "invalidValue"),
        ({"op": "replace", "path": "id", "value": "x"}, "mutability"),
        ({"op": "add", "path": "owners", "value": []}, "invalidPath"),
        ({"op": "add", "path": "members", "value": [{"value": "not an id"}]}, "invalidValue"),
        ({"op": "add", "path": "members", "value": None}, "invalidValue"),
        ({"op": "remove", "path": "members", "value": None}, "invalidValue"),
        ({"op": "remove", "path": 'members[display eq "x"]'}, "invalidFilter"),
        ({"op": "replace", "path": f'members[value eq "{ANA}"].display', "value": "x"}, "mutability"),
        ({"op": "add", "path": "members"}, "invalidValue"),
    ],
)
def test_what_cannot_be_done_is_refused_by_name(operation: dict[str, Any], kind: str) -> None:
    with pytest.raises(ScimInvalid) as refused:
        patch(operation)
    assert refused.value.scim_type == kind


def test_a_request_has_a_bounded_number_of_operations() -> None:
    with pytest.raises(ScimInvalid):
        patch(*[{"op": "remove", "path": "members", "value": []}] * (MAX_OPERATIONS + 1))


PLANNER, VIEWER = "demand-planner", "viewer"
MAPPED = Mapped({PLANNER: frozenset({"a", "b"}), VIEWER: frozenset({"c"})}, sent=frozenset({"a", "b", "c"}))
UNSENT = Mapped(MAPPED.pairs, sent=frozenset({"a", "c"}))


@pytest.mark.parametrize(
    ("mapped", "left", "joined", "groups", "held", "expected"),
    [
        (MAPPED, {PLANNER}, (), (), {PLANNER, VIEWER}, Decision(frozenset({PLANNER}), sign_out=True, left=True)),
        (MAPPED, {PLANNER}, (), {"b"}, {PLANNER}, Decision()),  # still in another group of the role
        (MAPPED, {PLANNER}, (), (), {VIEWER}, Decision()),  # a sign-in took it already
        (UNSENT, {PLANNER}, (), (), {PLANNER}, Decision(sign_out=True, left=True)),  # nobody can tell: the sign-in does
        (MAPPED, {"tenant-admin"}, (), (), {"tenant-admin"}, Decision()),  # no pair names the role any more
        (MAPPED, (), {VIEWER}, {"c"}, (), Decision(sign_out=True)),
        (MAPPED, (), {VIEWER}, {"c"}, {VIEWER}, Decision()),
        (MAPPED, (), {VIEWER}, (), (), Decision()),  # joined, and left again since
        (MAPPED, {PLANNER}, {VIEWER}, {"c"}, {PLANNER}, Decision(frozenset({PLANNER}), sign_out=True, left=True)),
    ],
)
def test_what_becomes_of_somebody(
    mapped: Mapped,
    left: Any,
    joined: Any,
    groups: Any,
    held: Any,
    expected: Decision,  # noqa: ANN401
) -> None:
    assert decide(mapped, left=left, joined=joined, groups=groups, held=held) == expected
