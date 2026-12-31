"""What the audit log holds: who did what to which thing, when and from where.

References only, never values: `details` carries ids, versions and counts, so the log can be kept for years
and read by a tenant's administrators without copying business data into it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntEnum, StrEnum
from ipaddress import IPv4Address, IPv6Address, ip_address
from uuid import UUID

MAX_USER_AGENT = 256

Detail = str | int | None


class ActorType(StrEnum):
    USER = "user"  # id: the identity provider's subject
    SYSTEM = "system"  # id: the workflow's id
    OPERATOR = "operator"  # id: the command an operator of the platform ran
    AGENT = "agent"  # id: the Bridge Agent's id, from its verified client certificate (#103)
    API_KEY = "api_key"  # id: the id of the API key that called (ADR-0024)
    PLATFORM_ADMIN = "platform_admin"  # id: the subject of a person of the Horizon team in their own realm (ADR-0031)
    SUPPLIER_USER = "supplier_user"  # id: the subject of a supplier's person in their own realm (ADR-0036)


@dataclass(frozen=True, slots=True)
class Actor:
    """Who acts. Made by one of the class methods, and passed to every service that changes state."""

    type: ActorType
    id: str
    ip: IPv4Address | IPv6Address | None = None
    user_agent: str | None = None

    def __post_init__(self) -> None:
        if not self.id:
            raise ValueError("an actor has an id")

    @property
    def user_id(self) -> str | None:
        """The user's id, None for an actor that is no user."""
        return self.id if self.type is ActorType.USER else None

    @classmethod
    def user(cls, user_id: str, *, host: str | None = None, user_agent: str | None = None) -> Actor:
        return cls(ActorType.USER, user_id, _ip(host), _clean(user_agent))

    @classmethod
    def system(cls, workflow_id: str) -> Actor:
        return cls(ActorType.SYSTEM, workflow_id)

    @classmethod
    def operator(cls, command: str) -> Actor:
        return cls(ActorType.OPERATOR, command)

    @classmethod
    def agent(cls, agent_id: str, *, host: str | None = None) -> Actor:
        return cls(ActorType.AGENT, agent_id, _ip(host))

    @classmethod
    def api_key(cls, key_id: str, *, host: str | None = None, user_agent: str | None = None) -> Actor:
        return cls(ActorType.API_KEY, key_id, _ip(host), _clean(user_agent))

    @classmethod
    def platform_admin(cls, subject: str) -> Actor:
        """No address and no browser: the tenant reads its log, and the event's id leads the team to the person."""
        return cls(ActorType.PLATFORM_ADMIN, subject)


class HashFormat(IntEnum):
    """What an event was written before or after (issue #498). It says what its proof covers and what goes with its
    address."""

    PLAIN = 1  # before: a locked digest may hold a hash of its address, so its request and trace ids go too
    PROOF = 2  # since: no digest ever depends on the address alone


@dataclass(frozen=True, slots=True)
class Event:
    """`ip`, `user_agent` and `address_salt` go 6 months after the event (`domain.address`). `address_proof` stays: the
    event's hash covers it instead of them."""

    id: UUID
    occurred_at: datetime
    actor_type: ActorType
    actor_id: str
    action: str
    target_type: str
    target_id: str
    details: Mapping[str, Detail] = field(default_factory=dict)
    request_id: str | None = None
    trace_id: str | None = None
    ip: str | None = None
    user_agent: str | None = None
    address_salt: bytes | None = None
    address_proof: bytes | None = None
    hash_format: HashFormat = HashFormat.PROOF

    @property
    def address_cleared(self) -> bool:
        """Whether it had an address or a browser, and all that has to go is gone."""
        left: tuple[str | bytes | None, ...] = (self.ip, self.user_agent, self.address_salt)
        if self.hash_format is HashFormat.PLAIN:
            left += (self.request_id, self.trace_id)
        return self.address_proof is not None and all(value is None for value in left)


def _ip(host: str | None) -> IPv4Address | IPv6Address | None:
    """The peer's address; None for a peer that has none (a Unix socket, a test client)."""
    try:
        address = None if host is None else ip_address(host)
    except ValueError:
        return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:  # an IPv4 peer of a dual-stack socket
        return address.ipv4_mapped
    return address


def _clean(text: str | None) -> str | None:
    """A header the caller wrote, as text that is safe to store and show: printable, and of bounded length."""
    if text is None:
        return None
    return "".join(ch for ch in text if ch.isprintable())[:MAX_USER_AGENT] or None
