"""The groups a tenant's directory sends over SCIM 2.0 (RFC 7643 §4.2; issue #591, ADR-0035). Pure: no I/O.

A request says what to change, whatever the group is now, so it is read into an `Edit` before the database is asked.
A pair of group and role of the SSO connection names a group by its `key`. `decide` says what a change of somebody's
groups means for them: a role may go, never come."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, cast
from uuid import UUID

from horizon.modules.tenancy.domain.errors import ScimInvalid
from horizon.modules.tenancy.domain.scim import MAX_PEOPLE, PATCH, checked_text, instant, is_wanted
from horizon.modules.tenancy.domain.scim_filter import GROUP, Path, parse_path

MAX_GROUPS = 1_000  # of a tenant
MAX_MEMBERS = MAX_PEOPLE  # of a group
MAX_MEMBERSHIPS = 200_000  # of a tenant
MAX_OPERATIONS = MAX_MEMBERS  # Entra ID and Okta may name each member who goes in an operation of its own
_READ_ONLY = frozenset({"id", "meta", "schemas"})
_NAMES = {"displayname": "displayName", "externalid": "externalId"}


@dataclass(frozen=True, slots=True)
class ScimGroup:
    """A group as a directory reads it back. `members` are None where they were not read."""

    id: UUID
    display_name: str = field(repr=False)
    external_id: str | None = field(repr=False)
    created_at: datetime
    updated_at: datetime
    members: tuple[UUID, ...] | None = field(default=None, repr=False)

    @property
    def key(self) -> str:
        """What a pair of group and role calls it, as the sign-in does: Entra ID sends its id, Okta the name."""
        return self.external_id or self.display_name


@dataclass(slots=True)
class Edit:
    """What a request changes. What it does not name stays."""

    names: dict[str, str | None] = field(default_factory=dict, repr=False)  # `displayname`, `externalid`
    replaces: bool = False  # nobody stays but `added`
    added: dict[UUID, None] = field(default_factory=dict, repr=False)  # in their order, each once
    removed: set[UUID] = field(default_factory=set, repr=False)
    nested: int = 0  # groups named as members: they are not followed

    # ---- reading it ---------------------------------------------------------------------------------------- #

    def put_all(self, attributes: Mapping[str, Any], *, adding: bool = False) -> None:
        """Several attributes at once. What Horizon does not have, or nobody may change, is ignored."""
        for name, value in attributes.items():
            try:
                path = parse_path(name)
            except ScimInvalid:
                continue
            if path.attribute in (*_NAMES, "members") and path.part is None and not path.filtered:
                self.put(path, value, adding=adding)

    def put(self, path: Path, value: object, *, adding: bool = False) -> None:
        name = _checked(path)
        if name != "members":
            text = checked_text(value, _NAMES[name])
            if name == "displayname" and text is None:
                raise ScimInvalid("a group needs a `displayName`")
            self.names[name] = text
            return
        if path.filtered:
            raise ScimInvalid("a member is added or removed, and has nothing to change", "mutability")
        found = self._members(value)
        if not adding:
            self.replaces, self.added, self.removed = True, {}, set()
        self.added |= dict.fromkeys(found)
        self.removed.difference_update(found)

    def remove(self, path: Path, operation: Mapping[str, Any]) -> None:
        name = _checked(path)
        if name == "displayname":
            raise ScimInvalid("a group always has a `displayName`", "mutability")
        if name == "externalid":
            self.names[name] = None
        elif path.filtered:
            self._remove(_filtered(path))
        elif "value" in operation:  # Entra ID names whom it removes in the value
            self._remove(self._members(operation["value"]))
        else:
            self.replaces, self.added, self.removed = True, {}, set()

    def _remove(self, members: Collection[UUID]) -> None:
        for each in members:
            self.added.pop(each, None)
        self.removed.update(members)

    def _members(self, value: object) -> list[UUID]:
        found: list[UUID] = []
        for position, entry in enumerate(value if isinstance(value, list) else [value], start=1):
            parts = {str(name).lower(): each for name, each in entry.items()} if isinstance(entry, Mapping) else {}
            if str(parts.get("type")).lower() == "group":
                self.nested += 1
                continue
            try:
                found.append(UUID(cast("str", parts["value"])))
            except (KeyError, ValueError, TypeError, AttributeError):
                raise ScimInvalid(f"member {position} has no `value` that is a user's id") from None
        return found


def _checked(path: Path) -> str:
    name = path.attribute
    if name in _READ_ONLY:
        raise ScimInvalid("this attribute cannot be changed", "mutability")
    if name not in (*_NAMES, "members"):
        raise ScimInvalid("no such attribute", "invalidPath")
    if path.part is not None:
        raise ScimInvalid("a member is added or removed, and has nothing to change", "mutability")
    if path.filtered and name != "members":
        raise ScimInvalid("only an attribute with several values takes a filter", "invalidPath")
    return name


def _filtered(path: Path) -> list[UUID]:
    if len(path.inside) != 1 or path.inside[0].path != "value":
        raise ScimInvalid('a member is named as `members[value eq "…"]`', "invalidFilter")
    try:
        return [UUID(str(path.inside[0].value))]
    except ValueError:
        return []  # nobody has it: no change, and no error (RFC 7644 §3.5.2.2)


def created(body: Mapping[str, Any]) -> Edit:
    edit = Edit()
    edit.put_all(body)
    if "displayname" not in edit.names:
        raise ScimInvalid("`displayName` is required")
    return edit


def replaced(body: Mapping[str, Any]) -> Edit:
    """What a `PUT` leaves out stays: nobody loses a role by an omission."""
    return created(body)


def patched(body: Mapping[str, Any]) -> Edit:
    """All the operations of a `PATCH`, in their order (RFC 7644 §3.5.2)."""
    schemas, operations = body.get("schemas"), body.get("Operations")
    if not isinstance(schemas, list) or PATCH not in schemas:
        raise ScimInvalid(f"`schemas` names {PATCH}", "invalidSyntax")
    if not isinstance(operations, list) or not 1 <= len(operations) <= MAX_OPERATIONS:
        raise ScimInvalid(f"a request has 1 to {MAX_OPERATIONS} operations", "invalidSyntax")
    edit = Edit()
    for operation in operations:
        _make(edit, operation)
    return edit


def _make(edit: Edit, operation: object) -> None:
    if not isinstance(operation, Mapping):
        raise ScimInvalid("an operation is an object", "invalidSyntax")
    named, path = operation.get("op"), operation.get("path")
    op = named.lower() if isinstance(named, str) else None
    if op not in ("add", "replace", "remove"):
        raise ScimInvalid("`op` is add, replace or remove", "invalidSyntax")
    if path is not None and not isinstance(path, str):
        raise ScimInvalid("`path` is a text", "invalidPath")
    if op == "remove":
        if not path:
            raise ScimInvalid("`remove` needs a path", "noTarget")
        edit.remove(parse_path(path), operation)
    elif "value" not in operation:
        raise ScimInvalid(f"`{op}` needs a value")
    elif path:
        edit.put(parse_path(path), operation["value"], adding=op == "add")
    elif isinstance(operation["value"], Mapping):
        edit.put_all(operation["value"], adding=op == "add")
    else:
        raise ScimInvalid("without a path, the value is an object of attributes")


# ---- what it means for somebody -------------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Mapped:
    """The pairs of group and role, and the groups that SCIM has sent, deleted ones included."""

    pairs: Mapping[str, frozenset[str]]  # by role, the keys of its groups
    sent: frozenset[str]

    def roles_of(self, key: str) -> frozenset[str]:
        return frozenset(role for role, keys in self.pairs.items() if key in keys)


@dataclass(frozen=True, slots=True)
class Decision:
    take: frozenset[str] = frozenset()
    sign_out: bool = False
    left: bool = False  # signed out for having left a group, and not only for having joined one

    def and_by(self, other: Decision) -> Decision:
        """What to do when either of two mappings can be the one that decides at a sign-in: take only what both take,
        and sign out when one of them does."""
        return Decision(self.take & other.take, self.sign_out or other.sign_out, self.left or other.left)


def decide(
    mapped: Mapped,
    *,
    left: Collection[str],
    joined: Collection[str],
    groups: Collection[str],
    held: Collection[str],
) -> Decision:
    """What becomes of somebody who may have left or joined the groups of these roles, who is now in the groups of the
    keys `groups` and holds the roles `held`. A role without a pair is nobody's by a group: the change of the pairs
    signed everybody out."""
    take: set[str] = set()
    sign_out = gone = False
    for role in set(left) & set(held):
        keys = mapped.pairs.get(role, frozenset())
        if not keys or not keys.isdisjoint(groups):
            continue
        sign_out = gone = True
        if keys <= mapped.sent:  # else somebody may be in the group that was not sent: the provider says, at a sign-in
            take.add(role)
    for role in set(joined) - set(held):
        if not mapped.pairs.get(role, frozenset()).isdisjoint(groups):
            sign_out = True  # the next sign-in gives the role
    return Decision(frozenset(take), sign_out, gone)


# ---- answers ------------------------------------------------------------------------------------------------------ #


def shown_group(group: ScimGroup, base: str, *, only: frozenset[str], without: frozenset[str]) -> dict[str, Any]:
    """The group as SCIM's JSON. Members are ids: no name and no address."""
    found: dict[str, Any] = {
        "schemas": [GROUP],
        "id": str(group.id),
        "externalId": group.external_id,
        "displayName": group.display_name,
        "members": None if group.members is None else [{"value": str(each), "type": "User"} for each in group.members],
        "meta": {
            "resourceType": "Group",
            "created": instant(group.created_at),
            "lastModified": instant(group.updated_at),
            "location": f"{base}/Groups/{group.id}",
        },
    }
    return {
        name: value
        for name, value in found.items()
        if value is not None and (name in ("schemas", "id") or is_wanted(name, only, without))
    }


def with_members(group: ScimGroup, members: Sequence[UUID]) -> ScimGroup:
    return replace(group, members=tuple(members))
