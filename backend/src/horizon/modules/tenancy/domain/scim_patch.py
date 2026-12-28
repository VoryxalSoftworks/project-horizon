"""SCIM's `PATCH` (RFC 7644 §3.5.2), as Entra ID and Okta send it: `"Replace"` or `"replace"`, with a path or with an
object of values. All of a request's operations are made, or none."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from horizon.modules.tenancy.domain.errors import ScimInvalid
from horizon.modules.tenancy.domain.scim import PATCH, Draft, Person
from horizon.modules.tenancy.domain.scim_filter import parse_path

MAX_OPERATIONS = 100


def patched(person: Person, body: Mapping[str, Any]) -> Person:
    """The person after the operations, in their order. Raises `ScimInvalid`."""
    if PATCH not in _list(body.get("schemas")):
        raise ScimInvalid(f"`schemas` names {PATCH}", "invalidSyntax")
    operations = _list(body.get("Operations"))
    if not 1 <= len(operations) <= MAX_OPERATIONS:
        raise ScimInvalid(f"a request has 1 to {MAX_OPERATIONS} operations", "invalidSyntax")
    draft = Draft(person)
    for operation in operations:
        _make(draft, operation)
    return draft.done()


def _make(draft: Draft, operation: object) -> None:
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
        draft.remove(parse_path(path))
        return
    if "value" not in operation:
        raise ScimInvalid(f"`{op}` needs a value")
    value = operation["value"]
    if path:
        draft.put(parse_path(path), value, adding=op == "add")
    elif isinstance(value, Mapping):
        draft.put_all(value)
    else:
        raise ScimInvalid("without a path, the value is an object of attributes")


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []
