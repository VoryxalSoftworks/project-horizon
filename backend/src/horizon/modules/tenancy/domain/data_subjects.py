"""What a user is told about their own data, and what they may have corrected (08 §8, ADR-0027). Pure: no I/O."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from horizon.modules.tenancy.domain.errors import InvalidCorrection
from horizon.modules.tenancy.domain.members import EMAIL

ANOTHER_USER = "another user"
_PEOPLE = frozenset({"user", "member", "supplier_person"})  # what an audit event's target is when it is a person
_NAME_LENGTH = 255  # the identity provider's limit
_EMAIL_LENGTH = 254


@dataclass(frozen=True, slots=True)
class Correction:
    """The new values; None leaves one as it is. Kept out of logs."""

    email: str | None = None
    first_name: str | None = None
    last_name: str | None = None

    def __repr__(self) -> str:
        return f"Correction({', '.join(self.fields)})"

    @property
    def fields(self) -> list[str]:
        """The names of what changes, never a value: this is what the audit log gets."""
        return [name for name in ("email", "first_name", "last_name") if getattr(self, name) is not None]


def correction_of(values: Mapping[str, object]) -> Correction:
    """Raises `InvalidCorrection` for an unknown field, a value that is no text or not valid, or nothing to correct."""
    unknown = values.keys() - {"email", "first_name", "last_name"}
    if unknown or not values:
        raise InvalidCorrection("a correction has email, first_name or last_name, and nothing else")
    clean: dict[str, str] = {}
    for name, value in values.items():
        text = value.strip() if isinstance(value, str) else ""
        if not text or not text.isprintable() or len(text) > _NAME_LENGTH:
            raise InvalidCorrection(f"{name} is not a text of 1 to {_NAME_LENGTH} printable characters")
        clean[name] = text
    if "email" in clean:
        clean["email"] = clean["email"].lower()
        if len(clean["email"]) > _EMAIL_LENGTH or not re.fullmatch(EMAIL, clean["email"]):
            raise InvalidCorrection("email is not an address")
    return Correction(**clean)


def shown_event(event: Mapping[str, object], user_id: str, own_ids: Collection[str]) -> dict[str, object]:
    """An audit event as its user may see it: nothing in it says who another person is.

    Of what they did, the export has their address and browser, and hides whom they did it to. Of what someone else did
    to their account, it hides who, from where and with what browser."""
    shown = dict(event)
    if shown["actor_id"] != user_id:
        shown.update(actor_id=None, ip=None, user_agent=None)
        if shown["actor_type"] in ("user", "supplier_user"):
            shown["actor_id"] = ANOTHER_USER
    if shown["target_type"] in _PEOPLE and shown["target_id"] not in own_ids:
        shown.update(target_id=ANOTHER_USER, details={})
    return shown
