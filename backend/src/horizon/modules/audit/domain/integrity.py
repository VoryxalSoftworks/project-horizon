"""What a check finds when it compares a day recomputed from the log with the day's sealed digest (08 §10).

Each finding names the tenant, the day and, for an event, its id. Never an event's content.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from enum import StrEnum
from uuid import UUID

from horizon.modules.audit.domain.address import address_due, proof_holds
from horizon.modules.audit.domain.chain import (
    DIGEST_SIZE,
    ChainEntry,
    DayChain,
    DigestFormat,
    chain_digest,
    event_hash,
    seal_day,
)
from horizon.modules.audit.domain.event import Event


class FindingKind(StrEnum):
    CHANGED = "changed"  # the event is in the log and in the digest, with another hash
    CLEARED_EARLY = "cleared-early"  # the address is gone, and the event is not 6 months old
    MISSING = "missing"  # the digest has the event, the log no longer does
    ADDED = "added"  # the log has an event the digest does not
    CHAIN = "chain"  # the digest does not follow the previous day's, or does not match its own events
    NO_DIGEST = "no-digest"  # a day that should be sealed has no digest
    REWRITTEN = "rewritten"  # the digest's key was written again after the seal


@dataclass(frozen=True, slots=True)
class Finding:
    tenant_id: UUID
    day: date
    kind: FindingKind
    event_id: UUID | None = None


def day_as_logged(
    tenant_id: UUID, day: date, events: Sequence[Event], first: DayChain | None = None, again: DayChain | None = None
) -> DayChain:
    """What the log says now, to compare with the day's digest `first`, in its format.

    A day in the first format that was sealed again (`again`) stands on both: an event must have the hash of the second
    seal, and that of the first one too for as long as its address is there to compute it."""
    form = DigestFormat.PROOF if first is None else first.format
    logged = seal_day(tenant_id, day, bytes(DIGEST_SIZE), events, form)
    if first is None or again is None:
        return logged
    by_id = {event.id: event for event in events}
    sealed = {entry.event_id: entry.hash for entry in first.entries}
    sealed_again = {entry.event_id: entry.hash for entry in again.entries}

    def entry_of(entry: ChainEntry) -> ChainEntry:
        event = by_id[entry.event_id]
        if sealed_again.get(event.id) != event_hash(tenant_id, event):
            return ChainEntry(event.id, b"")  # equals no hash
        return ChainEntry(event.id, sealed.get(event.id, b"")) if event.address_cleared else entry

    return replace(logged, entries=tuple(entry_of(entry) for entry in logged.entries))


def compare_again(
    first: DayChain, again: DayChain | None, *, expected_previous: bytes | None, versions: int
) -> list[Finding]:
    """Findings about a day's second seal itself. Its events are compared by `compare_day`, with `day_as_logged`."""
    findings = []
    if versions > 1:
        findings.append(Finding(first.tenant_id, first.day, FindingKind.REWRITTEN))
    follows = again is not None and expected_previous in (None, again.previous)
    if again is None or not follows or again.replaces != first.digest or not consistent(again):
        findings.append(Finding(first.tenant_id, first.day, FindingKind.CHAIN))
    return findings


def address_findings(tenant_id: UUID, day: date, events: Iterable[Event], *, now: datetime) -> list[Finding]:
    """The events cleared before their time, by the check's own clock, and those whose stored proof is not that of
    their address: once it is gone, they could not be proved."""
    findings = []
    for event in events:
        if event.address_cleared and address_due(event.occurred_at) > now:
            findings.append(Finding(tenant_id, day, FindingKind.CLEARED_EARLY, event.id))
        elif not proof_holds(event):
            findings.append(Finding(tenant_id, day, FindingKind.CHANGED, event.id))
    return findings


def compare_day(
    recomputed: DayChain, stored: DayChain | None, *, expected_previous: bytes | None, versions: int = 1
) -> list[Finding]:
    """Findings for one day. `expected_previous` is the previous day's sealed digest, or the tenant's genesis on
    its first day; None when the previous day has no digest (already a finding of its own)."""
    tenant, day = recomputed.tenant_id, recomputed.day
    if stored is None:
        return [Finding(tenant, day, FindingKind.NO_DIGEST)]
    findings: list[Finding] = []
    if versions > 1:
        findings.append(Finding(tenant, day, FindingKind.REWRITTEN))
    if (expected_previous is not None and stored.previous != expected_previous) or not consistent(stored):
        findings.append(Finding(tenant, day, FindingKind.CHAIN))
    sealed = {entry.event_id: entry.hash for entry in stored.entries}
    logged = {entry.event_id: entry.hash for entry in recomputed.entries}
    for event_id, value in sealed.items():
        if event_id not in logged:
            findings.append(Finding(tenant, day, FindingKind.MISSING, event_id))
        elif logged[event_id] != value:
            findings.append(Finding(tenant, day, FindingKind.CHANGED, event_id))
    findings += [Finding(tenant, day, FindingKind.ADDED, event_id) for event_id in logged if event_id not in sealed]
    return findings


def consistent(chain: DayChain) -> bool:
    """Whether the digest is the chain of its own events from its own previous value."""
    return chain_digest(chain.previous, chain.entries, chain.replaces) == chain.digest
