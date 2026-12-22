"""Feature flags: switches that keep a large feature dark until it is turned on (issue #80).

Every flag is defined here, in code, with the module that owns it and the date it expires: a flag is temporary,
and the backend check fails once one is past its date, so it is removed or extended in a reviewed change. A flag
is on by default in the environments it names and off in every other; a tenant's own choice, where the flag
allows one, overrides that default for the tenant. Asking for a flag that is not defined is an error, never
"off", so a misspelt key fails instead of hiding a feature silently.

Pure: no I/O. The tenant's choices are read and written by `tenancy.application.flags`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date

from horizon.modules.tenancy.domain.errors import FlagNotFound

KEY = re.compile(r"[a-z][a-z0-9_]{0,39}\.[a-z][a-z0-9_]{0,59}")
# The environments of `horizon.core.settings.Environment`; a test keeps the two equal.
ENVIRONMENTS: frozenset[str] = frozenset({"local", "ci", "preview", "sandbox", "dev", "staging", "production"})


@dataclass(frozen=True, slots=True)
class Flag:
    """One flag. `key` is `<owner>.<name>`: the owner is the module that removes the flag once it has shipped."""

    key: str
    owner: str
    expires: date
    description: str
    on_in: frozenset[str] = field(default_factory=frozenset)
    tenant_choice: bool = False  # whether a tenant admin may turn it on or off for the tenant

    def __post_init__(self) -> None:
        if not KEY.fullmatch(self.key):
            raise ValueError("a flag key is '<module>.<name>' in lowercase letters, digits and '_'")
        if self.key.split(".", 1)[0] != self.owner:
            raise ValueError("a flag key starts with its owner's module name")
        if not self.description.strip():
            raise ValueError("a flag says what it switches")
        if not self.on_in <= ENVIRONMENTS:
            raise ValueError(f"a flag is on by default only in known environments: {sorted(ENVIRONMENTS)}")

    def default(self, environment: str) -> bool:
        """Whether the flag is on in `environment` for a tenant that has made no choice."""
        return environment in self.on_in


# Every flag of the product. Add one with the feature it hides; remove it once the feature has shipped.
REGISTRY: tuple[Flag, ...] = ()


def find(flags: Iterable[Flag], key: str) -> Flag:
    """The flag named `key`. Raises FlagNotFound for any other key."""
    for flag in flags:
        if flag.key == key:
            return flag
    raise FlagNotFound("no feature flag has this key")


def evaluate(flags: Iterable[Flag], environment: str, choices: Mapping[str, bool]) -> dict[str, bool]:
    """Every flag's state for one tenant: its choice where the flag allows one, else the environment's default.
    A choice for a flag that no longer exists, or no longer allows one, is ignored."""
    states: dict[str, bool] = {}
    for flag in flags:
        choice = choices.get(flag.key) if flag.tenant_choice else None
        states[flag.key] = flag.default(environment) if choice is None else choice
    return states


def problems(flags: Iterable[Flag], today: date) -> list[str]:
    """What is wrong with a registry: duplicate keys and flags past their expiry. Empty when it is sound."""
    found: list[str] = []
    seen: set[str] = set()
    for flag in flags:
        if flag.key in seen:
            found.append(f"{flag.key}: defined twice")
        seen.add(flag.key)
        if flag.expires < today:
            found.append(f"{flag.key}: expired on {flag.expires.isoformat()}; {flag.owner} removes or extends it")
    return found
