"""Sealing the audit log's days and checking them against their digests (08 §10; issue #213).

Both run as the audit worker (`audit_rt`, and the audit bucket's identity), for one tenant at a time in its
context, so forced RLS shows them that tenant's events only.

A day is sealed once it is over and `SEAL_GRACE` has passed: an event's time is its insert, and its transaction
may commit a little later. An event that still lands in a sealed day is `added` at the next check.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.domain.chain import genesis, seal_day
from horizon.modules.audit.domain.event import Event
from horizon.modules.audit.domain.integrity import Finding, compare_day
from horizon.modules.audit.infrastructure.digests import DigestStore
from horizon.modules.audit.infrastructure.events_table import first_event_at, read_between

SEAL_GRACE = timedelta(hours=1)
ONE_DAY = timedelta(days=1)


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
    """Seal every closed day of the tenant that has no digest yet, in order: each day starts from the previous
    day's digest. A day already sealed is left as it is."""
    through = last_closed_day(now)
    first = await _first_day(unit_of_work, context)
    if first is None or first > through:
        return SealResult((), None)
    day, previous = through, None
    while day >= first:  # back to the newest sealed day: usually yesterday's is the only one missing
        stored = await digests.read(context.tenant_id, day)
        if stored is not None:
            previous = stored.chain.digest
            break
        day -= ONE_DAY
    sealed: list[date] = []
    day += ONE_DAY
    while day <= through:
        events = await _events(unit_of_work, context, day)
        chain = seal_day(context.tenant_id, day, previous or genesis(context.tenant_id), events)
        if await digests.write(chain):
            sealed.append(day)
            previous = chain.digest
        else:  # sealed meanwhile by another run: carry on from what is stored
            stored = await digests.read(context.tenant_id, day)
            assert stored is not None
            previous = stored.chain.digest
        day += ONE_DAY
    return SealResult(tuple(sealed), through)


async def check_period(
    unit_of_work: UnitOfWork, digests: DigestStore, context: TenantContext, start: date, end: date, *, now: datetime
) -> list[Finding]:
    """Recompute each day from `start` to `end` (inclusive, at most the last closed day) and compare it with its
    digest. A day before the tenant's first event is compared only when it has a digest: then its events are gone.
    """
    end = min(end, last_closed_day(now))
    first = await _first_day(unit_of_work, context)
    findings: list[Finding] = []
    expected = None
    if first is not None and start <= first:
        expected = genesis(context.tenant_id)
    else:
        before = await digests.read(context.tenant_id, start - ONE_DAY)
        expected = None if before is None else before.chain.digest
    day = start
    while day <= end:
        stored = await digests.read(context.tenant_id, day)
        if stored is None and (first is None or day < first):
            day += ONE_DAY
            continue
        recomputed = seal_day(context.tenant_id, day, expected or bytes(32), await _events(unit_of_work, context, day))
        findings += compare_day(
            recomputed,
            None if stored is None else stored.chain,
            expected_previous=expected,
            versions=0 if stored is None else stored.versions,
        )
        expected = None if stored is None else stored.chain.digest
        day += ONE_DAY
    return findings


async def _first_day(unit_of_work: UnitOfWork, context: TenantContext) -> date | None:
    async with unit_of_work.transaction(context) as connection:
        first = await first_event_at(connection)
    return None if first is None else first.astimezone(UTC).date()


async def _events(unit_of_work: UnitOfWork, context: TenantContext, day: date) -> list[Event]:
    since = datetime.combine(day, time(), UTC)
    async with unit_of_work.transaction(context) as connection:
        return await read_between(connection, since, since + ONE_DAY)
