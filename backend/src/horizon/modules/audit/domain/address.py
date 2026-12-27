"""The proof of an event's address and browser, and how long they are kept (08 §10; issue #498).

The database gives each event that has an address or a browser a random salt and a proof, a SHA-256 over the salt and
them. The event's hash covers the proof. Six months after the event the address, the browser and the salt go, and the
proof stays: the hash can still be computed, and nobody can guess the address from what is left.

The proof is computed here too, apart from the database's code: the check does not trust what it checks.
"""

from __future__ import annotations

import hashlib
import hmac
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from ipaddress import ip_interface

from horizon.modules.audit.domain.encoding import field
from horizon.modules.audit.domain.event import Event, HashFormat

ADDRESS_MONTHS = 6  # Marco Civil, art. 15; the database's `audit.address_retention()` says the same
LAST_LOOK_DAYS = 7  # a daily check that misses a few days still sees every event before it is due
_TAG = b"horizon-audit-address-v2"


def address_due(occurred_at: datetime) -> datetime:
    """When the address of an event may go: the same day and time 6 months later, or the last day of a shorter month."""
    return _months_on(occurred_at, ADDRESS_MONTHS)


def last_look(now: datetime) -> tuple[date, date]:
    """The first and last day of the events that the check reads once more before their addresses may go. Afterwards
    nothing tells an address cleared on time from one that was cleared early."""
    due = _months_on(now, -ADDRESS_MONTHS).date()
    return due - timedelta(days=1), due + timedelta(days=LAST_LOOK_DAYS)


def _months_on(moment: datetime, months: int) -> datetime:
    at = moment.astimezone(UTC)
    years, month = divmod(at.month - 1 + months, 12)
    year, month = at.year + years, month + 1
    return at.replace(year=year, month=month, day=min(at.day, monthrange(year, month)[1]))


def covered_proof(event: Event) -> bytes | None:
    """The proof that the event's hash covers: the stored one once the address is gone, and until then the one computed
    from the address. None for an event that never had one. An event cleared in part matches neither."""
    if event.address_cleared:
        return event.address_proof
    if all(value is None for value in (event.ip, event.user_agent, event.address_salt, event.address_proof)):
        return None
    digest = hashlib.sha256(_TAG + field(event.address_salt) + field(_address(event.ip)) + field(event.user_agent))
    if event.hash_format is HashFormat.PLAIN:
        digest.update(field(event.request_id) + field(event.trace_id))
    return digest.digest()


def proof_holds(event: Event) -> bool:
    """Whether the stored proof is the one that the hash covers. If not, nothing would prove the event once its address
    is gone."""
    covered = covered_proof(event)
    if covered is None or event.address_proof is None:
        return covered is event.address_proof
    return hmac.compare_digest(covered, event.address_proof)


def _address(ip: str | None) -> bytes | None:
    """As PostgreSQL's `inet_send` writes it: family, prefix length, a zero, the address's length and the address."""
    if ip is None:
        return None
    interface = ip_interface(ip)
    family = 2 if interface.version == 4 else 3
    packed = interface.ip.packed
    return bytes((family, interface.network.prefixlen, 0, len(packed))) + packed
