"""SCIM's filters, as far as Horizon has them: `eq`, joined by `and` (RFC 7644 §3.4.2.2; issue #134).

Entra ID and Okta send nothing else. Anything more is refused as `invalidFilter`, never ignored: a client that gets
everybody where it asked for one person would change the wrong one. The text is read once, left to right."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

from horizon.modules.tenancy.domain.errors import ScimInvalid

CORE = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP = "urn:ietf:params:scim:schemas:core:2.0:Group"
MAX_FILTER = 2000  # characters
_PATH = re.compile(r"[A-Za-z][\w.:$-]*")
_WORD = re.compile(r"[A-Za-z]+")
_JSON = json.JSONDecoder()

Value = str | bool | int | float | None


@dataclass(frozen=True, slots=True)
class Condition:
    """`path` equals `value`. `inside` are the conditions of `emails[...]`, on the same entry."""

    path: str  # lower case, without the core schema's name
    value: Value
    inside: tuple[Condition, ...] = ()


@dataclass(frozen=True, slots=True)
class Path:
    """What a change names: `emails[type eq "work"].value` is the attribute, the conditions and the part."""

    attribute: str  # lower case, without the core schema's name; another schema's name stays in front
    inside: tuple[Condition, ...] = ()
    part: str | None = None
    filtered: bool = False


def parse_filter(text: str) -> tuple[Condition, ...]:
    """The conditions, all of which must hold. Raises `ScimInvalid`."""
    if len(text) > MAX_FILTER:
        raise ScimInvalid("the filter is too long", "invalidFilter")
    reader = _Reader(text, "invalidFilter")
    found = reader.conditions(nested=True)
    reader.end()
    return found


def parse_path(text: str) -> Path:
    """A path of a `PATCH`. Raises `ScimInvalid`."""
    if len(text) > MAX_FILTER:
        raise ScimInvalid("the path is too long", "invalidPath")
    reader = _Reader(text, "invalidPath")
    name = reader.name()
    if not reader.takes("["):
        attribute, part = _split(name)
        reader.end()
        return Path(attribute, part=part)
    inside = reader.conditions(nested=False)
    reader.needs("]")
    part = reader.name() if reader.takes(".") else None
    reader.end()
    return Path(name, inside, part, filtered=True)


def without_schema(name: str) -> str:
    """A lower-case name of an attribute, without the core schema of users or of groups in front."""
    return name.removeprefix(f"{CORE.lower()}:").removeprefix(f"{GROUP.lower()}:")


def _split(name: str) -> tuple[str, str | None]:
    """An attribute and its part. The name of a schema has dots of its own."""
    schema, colon, local = name.rpartition(":")
    attribute, _, part = local.partition(".")
    return f"{schema}{colon}{attribute}", part or None


class _Reader:
    def __init__(self, text: str, scim_type: str) -> None:
        self._text = text
        self._at = 0
        self._type = scim_type

    def refuse(self, why: str) -> ScimInvalid:
        return ScimInvalid(why, self._type)

    def conditions(self, *, nested: bool) -> tuple[Condition, ...]:
        found = [self._condition(nested=nested)]
        while (word := self._match(_WORD)) is not None:
            if word.lower() != "and":
                raise self.refuse("only conditions joined by `and` are supported")
            found.append(self._condition(nested=nested))
        return tuple(found)

    def _condition(self, *, nested: bool) -> Condition:
        path = self.name()
        inside: tuple[Condition, ...] = ()
        if nested and self.takes("["):
            inside = self.conditions(nested=False)
            self.needs("]")
            if self.takes("."):
                path = f"{path}.{self.name()}"
        operator = self._match(_WORD)
        if operator is None or operator.lower() != "eq":
            raise self.refuse("only the operator `eq` is supported")
        return Condition(path, self._value(), inside)

    def _value(self) -> Value:
        self._space()
        if self._text[self._at : self._at + 1] in {*'"-0123456789'}:
            return self._string_or_number()
        word = self._match(_WORD)
        if word is not None and word.lower() in _WORDS:
            return _WORDS[word.lower()]
        raise self.refuse("a value is a JSON string, a number, true, false or null")

    def _string_or_number(self) -> str | int | float:
        try:
            value, end = _JSON.raw_decode(self._text, self._at)
        except ValueError:
            raise self.refuse("a value is not valid JSON") from None
        after = self._text[end : end + 1]
        # The decoder also takes `-Infinity`, which JSON does not have, and stops before what does not go on a number.
        if not isinstance(value, str) and (value == -math.inf or after.isalnum() or after in {"_", "."}):
            raise self.refuse("a value is not valid JSON")
        self._at = end
        found: str | int | float = value
        return found

    def name(self) -> str:
        found = self._match(_PATH)
        if found is None:
            raise self.refuse("the name of an attribute is missing")
        return without_schema(found.lower())

    def takes(self, mark: str) -> bool:
        if self._text.startswith(mark, self._at):
            self._at += len(mark)
            return True
        return False

    def needs(self, mark: str) -> None:
        self._space()
        if not self.takes(mark):
            raise self.refuse(f"`{mark}` is missing")

    def end(self) -> None:
        self._space()
        if self._at != len(self._text):
            raise self.refuse("there is more than can be read")

    def _space(self) -> None:
        while self._text[self._at : self._at + 1] == " ":
            self._at += 1

    def _match(self, pattern: re.Pattern[str]) -> str | None:
        self._space()
        found = pattern.match(self._text, self._at)
        if found is None:
            return None
        self._at = found.end()
        return found.group()


_WORDS: dict[str, Value] = {"true": True, "false": False, "null": None}
