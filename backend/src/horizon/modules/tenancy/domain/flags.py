"""Feature flags: switches that keep a large feature dark until it is turned on (issues #80 and #549).

Every flag is defined here, in code, with the module that owns it and the date it expires: a flag is temporary,
and the backend check fails once one is past its date, so it is removed or extended in a reviewed change. A flag
is on by default in the environments it names and off in every other. For one tenant, `decide` is the one place that
says who wins: the platform, then the tenant where the flag allows a choice, then that default. Asking for a flag that
is not defined is an error, never "off", so a misspelt key fails instead of hiding a feature silently.

Pure: no I/O. What the tenant and the platform said is read and written by `tenancy.application.flags`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum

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
        """Whether the flag is on in `environment` for a tenant that nobody decided it for."""
        return environment in self.on_in


# Every flag of the product. Add one with the feature it hides; remove it once the feature has shipped.
REGISTRY: tuple[Flag, ...] = ()


def find(flags: Iterable[Flag], key: str) -> Flag:
    """The flag named `key`. Raises FlagNotFound for any other key."""
    for flag in flags:
        if flag.key == key:
            return flag
    raise FlagNotFound("no feature flag has this key")


class DecidedBy(StrEnum):
    ENVIRONMENT = "environment"
    TENANT = "tenant"
    PLATFORM = "platform"


@dataclass(frozen=True, slots=True)
class Said:
    """What was said of flags for one tenant, by flag key. A flag that is not named is left to the next in line."""

    tenant: dict[str, bool] = field(default_factory=dict)
    platform: dict[str, bool] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Decision:
    enabled: bool
    by: DecidedBy


def decide(flag: Flag, environment: str, said: Said) -> Decision:
    """Whether the flag is on for the tenant, and who decided it: the platform, for any flag; else the tenant, where the
    flag allows a choice; else the environment."""
    platform = said.platform.get(flag.key)
    if platform is not None:
        return Decision(platform, DecidedBy.PLATFORM)
    choice = said.tenant.get(flag.key) if flag.tenant_choice else None
    if choice is not None:
        return Decision(choice, DecidedBy.TENANT)
    return Decision(flag.default(environment), DecidedBy.ENVIRONMENT)


def evaluate(flags: Iterable[Flag], environment: str, said: Said) -> dict[str, bool]:
    """Every flag's state for one tenant. What was said of a flag that no longer exists is ignored."""
    return {flag.key: decide(flag, environment, said).enabled for flag in flags}


@dataclass(frozen=True, slots=True)
class PlatformDecision:
    """What the platform says of one flag for one tenant. None: it leaves the flag to the tenant or the environment.
    `version` counts the changes and never starts again; 0 before the first."""

    enabled: bool | None = None
    version: int = 0

    @property
    def tag(self) -> str:
        """The version, for `If-Match`."""
        return "none" if self.version == 0 else str(self.version)


@dataclass(frozen=True, slots=True)
class FlagState:
    """One flag for one tenant, as a platform admin sees it: what holds, and what each of the three says."""

    flag: Flag
    decision: Decision
    environment: bool
    tenant: bool | None  # None: no choice, or the flag allows none
    platform: PlatformDecision


def state_of(flag: Flag, environment: str, choices: Mapping[str, bool], platform: PlatformDecision) -> FlagState:
    said = Said(dict(choices), {} if platform.enabled is None else {flag.key: platform.enabled})
    return FlagState(
        flag=flag,
        decision=decide(flag, environment, said),
        environment=flag.default(environment),
        tenant=choices.get(flag.key) if flag.tenant_choice else None,
        platform=platform,
    )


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
