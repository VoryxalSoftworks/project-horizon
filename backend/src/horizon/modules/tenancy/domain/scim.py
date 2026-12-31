"""The people a tenant's directory provisions over SCIM 2.0 (RFC 7643; issue #134, ADR-0033). Pure: no I/O.

Horizon keeps little of what a directory sends: who somebody is there, their name, their address, and whether they may
come in. The other attributes of the standard schemas are taken and dropped, as RFC 7644 §3.3 allows, so that a
directory needs no special setting. One of them is the `password` that Okta always sends."""

from __future__ import annotations

import unicodedata
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from horizon.modules.tenancy.domain.errors import ScimInvalid
from horizon.modules.tenancy.domain.members import normal_email
from horizon.modules.tenancy.domain.scim_filter import CORE, Condition, Path, parse_path, without_schema

LIST = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
MAX_PEOPLE = 10_000  # of a tenant, as many as the daily comparison of members takes (`members_sync.MAX_MEMBERS`)
MAX_PAGE = 200
MAX_TEXT = 256
SCIM_KIND = "scim-apply"  # its rows in core.due_work, the workflow's type and the `kind` of its id
SCIM_ITEM = "people"

# Attributes that a directory cannot change: named in a change they are refused, sent with the rest they are ignored.
_READ_ONLY = frozenset({"id", "meta", "schemas", "groups"})
# The rest of the core schema: taken and dropped.
_DROPPED = frozenset(
    {"nickname", "profileurl", "title", "usertype", "preferredlanguage", "locale", "timezone", "password"}
    | {"phonenumbers", "ims", "photos", "addresses", "entitlements", "roles", "x509certificates"}
)
_TEXTS = {"externalid": "external_id", "displayname": "display_name"}
_NAMES = {"givenname": "given_name", "familyname": "family_name"}
_NAME_PARTS = frozenset({"formatted", "middlename", "honorificprefix", "honorificsuffix", *_NAMES})


@dataclass(frozen=True, slots=True)
class Person:
    """What a directory says of somebody, as far as it is kept."""

    user_name: str = field(repr=False)
    external_id: str | None = field(default=None, repr=False)
    email: str | None = field(default=None, repr=False)  # as sent
    given_name: str | None = field(default=None, repr=False)
    family_name: str | None = field(default=None, repr=False)
    display_name: str | None = field(default=None, repr=False)
    active: bool = True

    @property
    def address(self) -> str:
        """The address the person signs in with: the one sent, or else the user name. Raises `ScimInvalid`."""
        try:
            return normal_email(self.email or self.user_name)
        except ValueError:
            raise ScimInvalid("a user needs an e-mail address, in `emails` or as `userName`") from None

    def changed(self, other: Person) -> list[str]:
        """The names of the attributes that differ."""
        return [each.name for each in fields(self) if getattr(self, each.name) != getattr(other, each.name)]


@dataclass(frozen=True, slots=True)
class ScimUser:
    """A person as a directory reads them back."""

    id: UUID
    person: Person
    refused: str | None  # why somebody inactive could not be shut out: `last_tenant_admin`, say
    created_at: datetime
    updated_at: datetime

    @property
    def has_access(self) -> bool:
        """What `active` answers. Somebody who could not be shut out yet still has access, and it says so."""
        return self.person.active or self.refused is not None


WAITING = "waiting"  # to be shut out, and it is not made yet


@dataclass(frozen=True, slots=True)
class PeopleCounts:
    """How many people the directory lists, and how many it shut out who still have access, deleted ones included."""

    active: int
    inactive: int
    with_access: int


@dataclass(frozen=True, slots=True)
class WithAccess:
    """Somebody inactive or deleted at the directory who still has access."""

    id: UUID
    email: str | None = field(repr=False)
    name: str | None = field(repr=False)
    deleted: bool
    asked_at: datetime
    reason: str  # the code of what kept their access, or `WAITING`


class Draft:
    """A person being changed, one attribute at a time. Names of attributes have no case (RFC 7643 §2.1)."""

    def __init__(self, person: Person | None = None) -> None:
        self._person = person or Person("")

    def done(self) -> Person:
        if not self._person.user_name:
            raise ScimInvalid("`userName` is required")
        return self._person

    def put_all(self, attributes: Mapping[str, Any]) -> None:
        """Several attributes at once, as in a body or in a change without a path. What Horizon does not have, or
        nobody may change, is ignored."""
        for name, value in attributes.items():
            path = _known(name)
            if path is not None and path.attribute not in _READ_ONLY:
                self.put(path, value)

    def put(self, path: Path, value: object, *, adding: bool = False) -> None:
        """Set what `path` names; null clears it. `adding` to several values leaves the others."""
        attribute = _checked(path)
        if attribute == "username":
            self._person = replace(self._person, user_name=checked_text(value, "userName") or "")
        elif attribute == "active":
            if value is not None:
                self._person = replace(self._person, active=_boolean(value))
        elif attribute in _TEXTS:
            self._set(_TEXTS[attribute], checked_text(value, attribute))
        elif attribute == "name":
            self._put_name(path, value)
        elif attribute == "emails":
            self._put_email(path, value, adding=adding)

    def remove(self, path: Path) -> None:
        attribute = _checked(path)
        if attribute in ("username", "active"):
            raise ScimInvalid("a user always has a `userName`, and is active or not", "mutability")
        if attribute == "emails" and path.part not in (None, "value"):
            return
        if attribute == "emails" and path.filtered and not self._has_email(path.inside):
            return  # nothing matches: no change, and no error (RFC 7644 §3.5.2.2)
        self.put(replace(path, inside=(), filtered=False), None)

    def _put_name(self, path: Path, value: object) -> None:
        if path.part is not None:
            if path.part in _NAMES:
                self._set(_NAMES[path.part], checked_text(value, path.part))
            return
        if value is None:
            self._set("given_name", None)
            self._set("family_name", None)
            return
        if not isinstance(value, Mapping):
            raise ScimInvalid("`name` is an object")
        for part, each in value.items():
            self._put_name(Path("name", part=part.lower()), each)

    def _put_email(self, path: Path, value: object, *, adding: bool) -> None:
        if path.filtered and not is_ours(path.inside) and not self._has_email(path.inside):
            if any(each.path == "value" for each in path.inside):
                raise ScimInvalid("no such address", "noTarget")
            return  # a home address, say: Horizon keeps the one of work
        if path.part is not None:
            if path.part == "value":
                self._set("email", checked_text(value, "emails"))
            return
        self._set("email", _work_address(value, instead_of=self._person.email if adding else None))

    def _has_email(self, conditions: Collection[Condition]) -> bool:
        email = self._person.email
        return email is not None and _entry_matches(conditions, {"value": email.lower(), "type": "work"})

    def _set(self, name: str, value: str | None) -> None:
        self._person = replace(self._person, **{name: value})  # type: ignore[arg-type]


def _known(name: str) -> Path | None:
    """A name in a body or in a change without a path. Entra ID writes `name.givenName` and whole paths there."""
    try:
        path = parse_path(name)
        _checked(path, read_only=True)
    except ScimInvalid:
        return None
    return path


def _checked(path: Path, *, read_only: bool = False) -> str:
    """The attribute, one that Horizon knows. Raises `ScimInvalid`."""
    name = path.attribute
    if name in _READ_ONLY and not read_only:
        raise ScimInvalid("this attribute cannot be changed", "mutability")
    if name == "name" and path.part is not None and path.part not in _NAME_PARTS:
        raise ScimInvalid("no such part of `name`", "invalidPath")
    if path.filtered and name not in ("emails", *_DROPPED):
        raise ScimInvalid("only an attribute with several values takes a filter", "invalidPath")
    if name in _READ_ONLY | _DROPPED | _TEXTS.keys() | {"username", "active", "name", "emails"}:
        return name
    if name.startswith("urn:"):  # the enterprise schema, or an extension of the customer's
        return name
    raise ScimInvalid("no such attribute", "invalidPath")


def checked_text(value: object, name: str) -> str | None:
    """A text to keep, or None for an empty one. Raises `ScimInvalid`."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ScimInvalid(f"`{name}` is a text")
    # Control characters, and halves of a character, which no database takes.
    if len(value) > MAX_TEXT or any(unicodedata.category(each) in ("Cc", "Cs") for each in value):
        raise ScimInvalid(f"`{name}` has at most {MAX_TEXT} characters, without control characters")
    return value


def _boolean(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):  # Entra ID sends "False" by default
        return value.lower() == "true"
    raise ScimInvalid("`active` is true or false")


def is_ours(conditions: Collection[Condition]) -> bool:
    """Whether the conditions name the one address that Horizon keeps, the primary one of work."""
    return all(
        (each.path == "type" and _same(each.value, "work")) or (each.path == "primary" and each.value is True)
        for each in conditions
    )


def _entry_matches(conditions: Collection[Condition], entry: Mapping[str, str]) -> bool:
    return all(
        each.value is True if each.path == "primary" else _same(each.value, entry.get(each.path)) for each in conditions
    )


def _same(value: object, text: str | None) -> bool:
    return isinstance(value, str) and text is not None and value.lower() == text.lower()


def _work_address(value: object, *, instead_of: str | None = None) -> str | None:
    """The address of work, else the primary one, else the first, unless there is one to replace."""
    if value is None:
        return instead_of
    entries = value if isinstance(value, list) else [value]
    found: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ScimInvalid("`emails` is a list of objects")
        parts = {str(name).lower(): each for name, each in entry.items()}
        if parts.get("value"):
            found.append(parts)
    if instead_of is not None:
        found = [each for each in found if _same(each.get("type"), "work") or each.get("primary") is True]
    if not found:
        return instead_of
    best = min(found, key=lambda each: (not _same(each.get("type"), "work"), each.get("primary") is not True))
    return checked_text(best["value"], "emails")


# ---- answers --------------------------------------------------------------------------------------------------- #


def shown(user: ScimUser, base: str, *, only: frozenset[str], without: frozenset[str]) -> dict[str, Any]:
    """The user as SCIM's JSON. `only` and `without` are lower-case names that the client asks for or leaves out;
    `id` and `schemas` are always there."""
    person = user.person
    name = {"givenName": person.given_name, "familyName": person.family_name}
    name = {part: value for part, value in name.items() if value is not None}
    found: dict[str, Any] = {
        "schemas": [CORE],
        "id": str(user.id),
        "externalId": person.external_id,
        "userName": person.user_name,
        "name": name or None,
        "displayName": person.display_name,
        "emails": None if person.email is None else [{"value": person.email, "type": "work", "primary": True}],
        "active": user.has_access,
        "meta": {
            "resourceType": "User",
            "created": instant(user.created_at),
            "lastModified": instant(user.updated_at),
            "location": f"{base}/Users/{user.id}",
        },
    }
    return {
        each: value
        for each, value in found.items()
        if value is not None and (each in ("schemas", "id") or is_wanted(each, only, without))
    }


def names_of(text: str | None) -> frozenset[str]:
    """The attributes a client names in `attributes` or `excludedAttributes`."""
    names = (without_schema(each.strip().lower()) for each in (text or "").split(","))
    return frozenset(each for each in names if each)


def is_wanted(name: str, only: frozenset[str], without: frozenset[str]) -> bool:
    name = name.lower()
    return name not in without and (not only or name in {each.partition(".")[0] for each in only})


def instant(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
