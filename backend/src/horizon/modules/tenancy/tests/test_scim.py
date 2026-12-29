"""SCIM's rules without a database (issue #134): filters, bodies, `PATCH`, and what is answered."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from horizon.modules.tenancy.domain.errors import ScimInvalid
from horizon.modules.tenancy.domain.scim import PATCH, Draft, Person, ScimUser, names_of, shown
from horizon.modules.tenancy.domain.scim_filter import CORE, Condition, parse_filter, parse_path
from horizon.modules.tenancy.domain.scim_patch import MAX_OPERATIONS, patched

ANA = Person("ana@example.test", "a-1", "ana@example.test", "Ana", "Silva", "Ana Silva")
WORK = 'emails[type eq "work"].value'


def of(**attributes: Any) -> Person:  # noqa: ANN401
    draft = Draft()
    draft.put_all({"userName": "ana@example.test", **attributes})
    return draft.done()


def change(*operations: dict[str, Any], person: Person = ANA) -> Person:
    return patched(person, {"schemas": [PATCH], "Operations": list(operations)})


def refusal(call: Any, *args: Any) -> str:  # noqa: ANN401
    with pytest.raises(ScimInvalid) as refused:
        call(*args)
    assert refused.value.scim_type is not None
    return refused.value.scim_type


def test_a_filter_is_read() -> None:
    assert parse_filter('userName eq "ana@example.test"') == (Condition("username", "ana@example.test"),)
    assert parse_filter(f'{CORE}:USERNAME EQ "a \\"b\\"" and active eq true') == (
        Condition("username", 'a "b"'),
        Condition("active", True),
    )
    assert parse_filter(f'{WORK} eq "x@y.z"') == (Condition("emails.value", "x@y.z", (Condition("type", "work"),)),)


@pytest.mark.parametrize(
    "text",
    [
        *("", " ", "userName", "userName eq", 'eq "a"', 'userName eq "a', "userName eq ana", 'userName eq "a" "b"'),
        *('userName co "a"', "userName pr", 'userName eq "a" or active eq true', 'not (userName eq "a")'),
        *('(userName eq "a")', 'userName eq "a" and', 'emails[type eq "work"', "userName eq 1x", 'userName eq "\\x"'),
        *(
            'userName eq "a',
            'userName eq "' + '\\"' * 900,
            "userName eq 1.",
            "userName eq 01",
            "userName eq -",
            "userName eq -Infinity",
        ),
        f'userName eq "{"a" * 3000}"',
    ],
)
def test_a_filter_that_is_not_supported_is_refused_and_never_ignored(text: str) -> None:
    assert refusal(parse_filter, text) == "invalidFilter"


def test_a_long_filter_is_read_in_a_moment() -> None:
    for text in ('"' * 1999, "a" * 1999, 'a eq "' + "\\" * 1900, "a eq true and " * 140):
        refusal(parse_filter, text)


def test_a_path_is_read() -> None:
    assert parse_path("name.givenName") == parse_path(f"{CORE}:name.givenName")
    assert (parse_path("name.givenName").attribute, parse_path("name.givenName").part) == ("name", "givenname")
    path = parse_path("urn:ietf:params:scim:schemas:extension:enterprise:2.0:User:manager.value")
    assert (path.attribute.rpartition(":")[2], path.part) == ("manager", "value")
    for text in ("", "emails[", "emails[]", 'emails[type eq "work"].', "a b", "[a eq 1]"):
        assert refusal(parse_path, text) == "invalidPath"


def test_what_is_kept_and_what_is_dropped() -> None:
    found = of(
        schemas=[CORE],
        id="mine",
        externalId="a-1",
        name={"givenName": "Ana", "familyName": "Silva", "formatted": "x"},
        displayName="Ana Silva",
        emails=[{"value": "home@example.test", "type": "home"}, {"value": "Ana@Example.test", "type": "work"}],
        password="synthetic",  # noqa: S106
        title="Planner",
        phoneNumbers=[{"value": "1"}],
        locale=None,
        somethingElse=1,
        **{"urn:ietf:params:scim:schemas:extension:enterprise:2.0:User": {"department": "x"}},
    )
    assert found == Person("ana@example.test", "a-1", "Ana@Example.test", "Ana", "Silva", "Ana Silva")
    assert found.address == "ana@example.test"
    assert "synthetic" not in repr(found) and "ana" not in repr(found).lower()


def test_the_address_is_the_one_of_work_else_the_primary_else_the_user_name() -> None:
    first, primary = {"value": "a@x.test"}, {"value": "b@x.test", "primary": True}
    assert of(emails=[first, primary]).address == "b@x.test"
    assert of(emails=[first]).address == "a@x.test"
    assert of(emails=[]).address == of(emails=None).address == "ana@example.test"
    assert refusal(lambda: of(userName="ana").address) == "invalidValue"


@pytest.mark.parametrize(
    "attributes",
    [
        *({"userName": None}, {"userName": 1}, {"userName": "a" * 257}, {"userName": "a\x00"}, {"userName": "\ud800"}),
        *({"active": "yes"}, {"active": 0}, {"name": "Ana"}, {"emails": ["a@x.test"]}, {"displayName": ["x"]}),
    ],
)
def test_a_value_that_cannot_be_kept_is_refused(attributes: dict[str, Any]) -> None:
    assert refusal(lambda: of(**attributes)) == "invalidValue"


@pytest.mark.parametrize(
    "operation",
    [
        {"op": "Replace", "path": "active", "value": "False"},
        {"op": "replace", "path": "active", "value": False},
        {"op": "replace", "value": {"active": False}},
        {"op": "Add", "path": "ACTIVE", "value": False},
        {"op": "replace", "path": f"{CORE}:active", "value": "false"},
    ],
)
def test_every_way_to_say_that_somebody_is_out(operation: dict[str, Any]) -> None:
    assert not change(operation).active
    assert change(operation).changed(ANA) == ["active"]


def test_attributes_are_changed_with_a_path_or_by_name() -> None:
    by_path = change(
        {"op": "Replace", "path": "name.givenName", "value": "Bia"},
        {"op": "Add", "path": WORK, "value": "bia@example.test"},
        {"op": "Replace", "path": "title", "value": "x"},
        {"op": "Replace", "path": 'phoneNumbers[type eq "work"].value', "value": "1"},
        {"op": "Replace", "path": 'emails[type eq "home"].value', "value": "home@example.test"},
    )
    by_name = change(
        {"op": "replace", "value": {"name.givenName": "Bia", WORK: "bia@example.test", "title": "x", "id": "y"}}
    )
    assert by_path == by_name == Person("ana@example.test", "a-1", "bia@example.test", "Bia", "Silva", "Ana Silva")


def test_adding_an_address_leaves_the_one_of_work() -> None:
    home, work = {"value": "home@example.test", "type": "home"}, {"value": "new@example.test", "type": "work"}
    assert change({"op": "add", "path": "emails", "value": [home]}) == ANA
    assert change({"op": "add", "path": "emails", "value": [home, work]}).email == "new@example.test"
    assert change({"op": "replace", "path": "emails", "value": [home]}).email == "home@example.test"
    by_value = {"op": "replace", "path": 'emails[value eq "ANA@example.test"].value', "value": "new@example.test"}
    assert change(by_value).email == "new@example.test"
    other = {"op": "replace", "path": 'emails[value eq "other@example.test"].value', "value": "x@example.test"}
    assert refusal(change, other) == "noTarget"


def test_what_is_removed_is_gone_and_removing_nothing_is_no_error() -> None:
    assert change({"op": "Remove", "path": "displayName"}).display_name is None
    assert change({"op": "remove", "path": "name"}).family_name is None
    assert change({"op": "remove", "path": 'emails[type eq "work"]'}).email is None
    assert change({"op": "remove", "path": 'emails[value eq "other@example.test"]'}) == ANA
    assert change({"op": "remove", "path": 'emails[type eq "home"].value'}) == ANA


@pytest.mark.parametrize(
    ("operation", "scim_type"),
    [
        ({"op": "remove"}, "noTarget"),
        ({"op": "move", "path": "active", "value": 1}, "invalidSyntax"),
        ({"op": "replace", "path": "active"}, "invalidValue"),
        ({"op": "replace", "value": "x"}, "invalidValue"),
        ({"op": "replace", "path": "nothing", "value": "x"}, "invalidPath"),
        ({"op": "replace", "path": "name.nothing", "value": "x"}, "invalidPath"),
        ({"op": "replace", "path": 'userName[type eq "x"]', "value": "x"}, "invalidPath"),
        ({"op": "replace", "path": "id", "value": "x"}, "mutability"),
        ({"op": "add", "path": "groups", "value": []}, "mutability"),
        ({"op": "remove", "path": "userName"}, "mutability"),
        ({"op": "remove", "path": "active"}, "mutability"),
        ("x", "invalidSyntax"),
    ],
)
def test_one_operation_that_cannot_be_made_refuses_the_request(operation: Any, scim_type: str) -> None:  # noqa: ANN401
    good = {"op": "replace", "path": "active", "value": False}
    assert refusal(change, good, operation) == scim_type


def test_a_patch_names_its_schema_and_has_a_bound() -> None:
    good = {"op": "replace", "path": "active", "value": False}
    assert refusal(patched, ANA, {"Operations": [good]}) == "invalidSyntax"
    assert refusal(patched, ANA, {"schemas": [PATCH]}) == "invalidSyntax"
    assert refusal(change, *[good] * (MAX_OPERATIONS + 1)) == "invalidSyntax"


def test_what_is_answered() -> None:
    at = datetime(2027, 1, 2, 3, 4, 5, 6000, tzinfo=UTC)
    user = ScimUser(UUID(int=1), ANA, None, at, at)
    everything = shown(user, "https://x/v1/scim/v2", only=frozenset(), without=frozenset())
    assert everything["emails"] == [{"value": "ana@example.test", "type": "work", "primary": True}]
    assert everything["meta"]["created"] == "2027-01-02T03:04:05.006Z"
    assert everything["meta"]["location"] == f"https://x/v1/scim/v2/Users/{UUID(int=1)}"

    some = shown(user, "", only=names_of(f"userName, {CORE}:name.givenName"), without=frozenset())
    assert set(some) == {"schemas", "id", "userName", "name"}
    others = shown(user, "", only=frozenset(), without=names_of("emails,id"))
    assert set(others) == set(everything) - {"emails"}
    alone = shown(ScimUser(user.id, Person("ana"), None, at, at), "", only=frozenset(), without=frozenset())
    assert set(alone) == {"schemas", "id", "userName", "active", "meta"}


def test_somebody_who_could_not_be_shut_out_reads_as_active() -> None:
    at, out = datetime(2027, 1, 1, tzinfo=UTC), Person("ana@example.test", active=False)
    assert not ScimUser(UUID(int=1), out, None, at, at).has_access
    assert ScimUser(UUID(int=1), out, "last_tenant_admin", at, at).has_access
