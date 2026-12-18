"""Sealing the audit log's days and checking them against their digests (08 §10; issue #213).

Both run as the audit worker (`audit_rt`, and the audit bucket's identity), for one tenant at a time in its
context, so forced RLS shows them that tenant's events only.

A day is sealed once it is over and `SEAL_GRACE` has passed: an event's time is its insert, and its transaction
may commit a little later. An event that still lands in a sealed day is `added` at the next check.

A tenant's first day is the earlier of its first event's day and its first digest's day. The log alone would not
do: deleting the first days' events would move it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.domain.chain import DayChain, genesis, seal_day
from horizon.modules.audit.domain.errors import AuditError
from horizon.modules.audit.domain.event import Event
from horizon.modules.audit.domain.integrity import Finding, FindingKind, compare_day
from horizon.modules.audit.infrastructure.digests import DigestStore
from horizon.modules.audit.infrastructure.events_table import first_event_at, read_between

SEAL_GRACE = timedelta(hours=1)
ONE_DAY = timedelta(days=1)


class SealBlocked(AuditError):
    """A day cannot be sealed: the digest it would follow is not a digest. Run the check, then an incident."""

    code = "audit_seal_blocked"
    status = 409
    title = "Audit day cannot be sealed"


@dataclass(frozen=True, slots=True)
class SealResult:
    sealed: tuple[date, ...]  # the days this call sealed, oldest first
    through: date | None  # the newest day with a digest after it; None for a tenant with no event yet


def last_closed_day(now: datetime) -> date:
    """The newest day that may be sealed at `now`."""
    return (now.astimezone(UTC) - SEAL_GRACE).date() - ONE_DAY


async def seal_pending(
    unit_of_work: UnitOfWork, digests: DigestStore, context: TenantContext, *, now: datetime
) -> SealResult:
    """Seal every closed day after the tenant's newest digest, in order: each day starts from the previous day's
    digest. A day already sealed is left as it is. Days before the newest digest are never sealed again."""
    through = last_closed_day(now)
    first = await _first_day(unit_of_work, digests, context)
    if first is None or first > through:
        return SealResult((), None)
    day, previous = through, genesis(context.tenant_id)
    while day >= first:  # back to the newest sealed day: usually yesterday's is the only one missing
        stored = await digests.read(context.tenant_id, day)
        if stored is not None:
            previous = _digest_of(stored.chain, day)
            break
        day -= ONE_DAY
    sealed: list[date] = []
    day += ONE_DAY
    while day <= through:
        chain = seal_day(context.tenant_id, day, previous, await _events(unit_of_work, context, day))
        if await digests.write(chain):
            sealed.append(day)
            previous = chain.digest
        else:  # sealed meanwhile by another run: carry on from what is stored
            stored = await digests.read(context.tenant_id, day)
            if stored is None:  # written and not yet listed: the next run carries on from it
                break
            previous = _digest_of(stored.chain, day)
        day += ONE_DAY
    return SealResult(tuple(sealed), through)


async def check_period(
    unit_of_work: UnitOfWork, digests: DigestStore, context: TenantContext, start: date, end: date, *, now: datetime
) -> list[Finding]:
    """Recompute each day from `start` to `end` (inclusive, at most the last closed day) and compare it with its
    digest. A day before the tenant's first day is compared only when it has a digest."""
    end = min(end, last_closed_day(now))
    first = await _first_day(unit_of_work, digests, context)
    findings: list[Finding] = []
    before = await digests.read(context.tenant_id, start - ONE_DAY) if start > date.min else None
    if before is not None:
        expected = before.chain.digest if before.chain is not None else None
    else:
        expected = genesis(context.tenant_id) if first is not None and start <= first else None
    day = start
    while day <= end:
        stored = await digests.read(context.tenant_id, day)
        if stored is None and (first is None or day < first):
            day += ONE_DAY
            continue
        if stored is not None and stored.chain is None:
            findings.append(Finding(context.tenant_id, day, FindingKind.CHAIN))
            if stored.versions > 1:
                findings.append(Finding(context.tenant_id, day, FindingKind.REWRITTEN))
            expected = None
            day += ONE_DAY
            continue
        recomputed = seal_day(context.tenant_id, day, expected or bytes(32), await _events(unit_of_work, context, day))
        findings += compare_day(
            recomputed,
            None if stored is None else stored.chain,
            expected_previous=expected,
            versions=0 if stored is None else stored.versions,
        )
        expected = None if stored is None or stored.chain is None else stored.chain.digest
        day += ONE_DAY
    return findings


def _digest_of(chain: DayChain | None, day: date) -> bytes:
    if chain is None:
        raise SealBlocked(f"the digest of {day.isoformat()} is not a digest of this tenant and day")
    return chain.digest


async def _first_day(unit_of_work: UnitOfWork, digests: DigestStore, context: TenantContext) -> date | None:
    async with unit_of_work.transaction(context) as connection:
        first_event = await first_event_at(connection)
    days = [d for d in (await digests.first_day(context.tenant_id),) if d is not None]
    if first_event is not None:
        days.append(first_event.astimezone(UTC).date())
    return min(days, default=None)


async def _events(unit_of_work: UnitOfWork, context: TenantContext, day: date) -> list[Event]:
    since = datetime.combine(day, time(), UTC)
    async with unit_of_work.transaction(context) as connection:
        return await read_between(connection, since, since + ONE_DAY)
