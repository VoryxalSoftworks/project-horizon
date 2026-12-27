"""Sealing the audit log's days and checking them against their digests (08 §10; issue #213).

Both run as the audit worker (`audit_rt`, and the audit bucket's identity), for one tenant at a time in its
context, so forced RLS shows them that tenant's events only.

A day is sealed once it is over and `SEAL_GRACE` has passed: an event's time is its insert, and its transaction
may commit a little later. An event that still lands in a sealed day is `added` at the next check.

A tenant's first day is the earlier of its first event's day and its first digest's day. The log alone would not
do: deleting the first days' events would move it.

Whole months of the log go 5 years after they ended (issue #464). The check works out which may be gone from its own
clock (`kept_from`), and skips a day only when it is of such a month and the log has no partition for it. It never reads
the database's list of what was dropped: whoever can alter the log could write there too.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from horizon.core.tenancy import TenantContext
from horizon.core.unit_of_work import UnitOfWork
from horizon.modules.audit.domain.chain import DayChain, DigestFormat, genesis, seal_day
from horizon.modules.audit.domain.event import Event
from horizon.modules.audit.domain.integrity import Finding, FindingKind, compare_day
from horizon.modules.audit.domain.schedule import DIGEST_LIFE, kept_from
from horizon.modules.audit.infrastructure.digests import DigestStore
from horizon.modules.audit.infrastructure.events_table import first_event_at, has_partition, read_between

SEAL_GRACE = timedelta(hours=1)
ONE_DAY = timedelta(days=1)


class SealBlocked(RuntimeError):
    """A day cannot be sealed: the digest it would follow is not a digest. Run the check, then an incident.

    Raised only to the audit worker and the operator commands, never over HTTP."""


@dataclass(frozen=True, slots=True)
class SealResult:
    sealed: tuple[date, ...]  # the days this call sealed, oldest first
    through: date | None  # the newest day with a digest after it; None for a tenant with no event yet


@dataclass(frozen=True, slots=True)
class CheckResult:
    findings: tuple[Finding, ...]
    dropped: tuple[date, ...]  # the months (their first day) not compared: older than 5 years, and gone from the log
    unproved: tuple[date, ...] = ()  # the months still in the log with days whose digests may have expired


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
) -> CheckResult:
    """Recompute each day from `start` to `end` (inclusive, at most the last closed day) and compare it with its
    digest. A day before the tenant's first day is compared only when it has a digest, and one of a month that retention
    dropped is not compared at all."""
    kept = kept_from(now)
    dropped: set[date] = set()
    unproved: set[date] = set()
    digests_from = now.astimezone(UTC).date() - DIGEST_LIFE  # an earlier day's digest may have expired
    end = min(end, last_closed_day(now))
    first = await _first_day(unit_of_work, digests, context)
    findings: list[Finding] = []
    before = await digests.read(context.tenant_id, start - ONE_DAY) if start > date.min else None
    if before is not None:
        expected = before.chain.digest if before.chain is not None else None
    else:
        # Once digests expire, the first one left need not be the tenant's first.
        expected = genesis(context.tenant_id) if first is not None and start <= first and first > digests_from else None
    for day in _days(start, end):
        stored = await digests.read(context.tenant_id, day)
        month, unknown = day.replace(day=1), stored is None and (first is None or day < first)
        if unknown and day >= kept:
            continue
        # The events first: when the partition is still there afterwards, a drop did not take them meanwhile.
        events = [] if month in dropped else await _events(unit_of_work, context, day)
        if day < kept and (month in dropped or not await _in_the_log(unit_of_work, context, day)):
            dropped.add(month)
            expected = None if stored is None or stored.chain is None else stored.chain.digest
            continue
        if unknown:  # before the tenant, or its digest expired and its events are gone: nothing can tell
            if day < digests_from:
                unproved.add(month)
            continue
        if stored is not None and stored.chain is None:
            findings.append(Finding(context.tenant_id, day, FindingKind.CHAIN))
            if stored.versions > 1:
                findings.append(Finding(context.tenant_id, day, FindingKind.REWRITTEN))
            expected = None
            continue
        form = DigestFormat.PROOF if stored is None or stored.chain is None else stored.chain.format
        recomputed = seal_day(context.tenant_id, day, expected or bytes(32), events, form)
        findings += compare_day(
            recomputed,
            None if stored is None else stored.chain,
            expected_previous=expected,
            versions=0 if stored is None else stored.versions,
        )
        expected = None if stored is None or stored.chain is None else stored.chain.digest
    return CheckResult(tuple(findings), tuple(sorted(dropped)), tuple(sorted(unproved)))


def _days(start: date, end: date) -> Iterator[date]:
    return (start + number * ONE_DAY for number in range((end - start).days + 1))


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


async def _in_the_log(unit_of_work: UnitOfWork, context: TenantContext, day: date) -> bool:
    async with unit_of_work.transaction(context) as connection:
        return await has_partition(connection, datetime.combine(day, time(), UTC))
