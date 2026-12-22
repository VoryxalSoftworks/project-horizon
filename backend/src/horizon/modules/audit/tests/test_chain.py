from datetime import UTC, date, datetime, timedelta, timezone
from uuid import UUID

import pytest

from horizon.modules.audit.domain.chain import (
    FORMAT_VERSION,
    DayChain,
    event_hash,
    genesis,
    seal_day,
)
from horizon.modules.audit.domain.event import ActorType, Event

TENANT = UUID("01890000-0000-7000-8000-000000000001")
DAY = date(2026, 12, 18)


def _event(n: int, *, at: datetime | None = None, **changes: object) -> Event:
    fields: dict[str, object] = {
        "id": UUID(f"01890000-0000-7000-8000-{n:012d}"),
        "occurred_at": at or datetime(2026, 12, 18, 10, 0, n, 123456, tzinfo=UTC),
        "actor_type": ActorType.USER,
        "actor_id": "subject-1",
        "action": "upload.requested",
        "target_type": "upload",
        "target_id": "u-1",
        "details": {"rows": 10, "version": "3", "none": None},
        "request_id": "req-1",
        "trace_id": "0" * 32,
        "ip": "10.0.0.1",
        "user_agent": "agent",
    }
    fields.update(changes)
    return Event(**fields)  # type: ignore[arg-type]


def test_the_event_hash_matches_the_reference_vector() -> None:
    # A change to the encoding breaks every stored digest: bump FORMAT_VERSION instead of editing this value.
    assert FORMAT_VERSION == 1
    assert event_hash(TENANT, _event(1)).hex() == "a39459c7275f6cdb9b5383f0c6d31a7331727cab66227803c0260826f4c275b6"


def test_every_column_is_in_the_hash() -> None:
    base = event_hash(TENANT, _event(1))
    variants = {
        "tenant": event_hash(UUID(int=TENANT.int + 1), _event(1)),
        "occurred_at": event_hash(TENANT, _event(1, at=datetime(2026, 12, 18, 10, 0, 1, 123457, tzinfo=UTC))),
        "actor_type": event_hash(TENANT, _event(1, actor_type=ActorType.SYSTEM)),
        "actor_id": event_hash(TENANT, _event(1, actor_id="subject-2")),
        "action": event_hash(TENANT, _event(1, action="upload.completed")),
        "target_type": event_hash(TENANT, _event(1, target_type="batch")),
        "target_id": event_hash(TENANT, _event(1, target_id="u-2")),
        "details": event_hash(TENANT, _event(1, details={"rows": 11, "version": "3", "none": None})),
        "request_id": event_hash(TENANT, _event(1, request_id=None)),
        "trace_id": event_hash(TENANT, _event(1, trace_id="1" * 32)),
        "ip": event_hash(TENANT, _event(1, ip="10.0.0.2")),
        "user_agent": event_hash(TENANT, _event(1, user_agent="")),
    }
    assert all(value != base for value in variants.values())
    assert len(set(variants.values())) == len(variants)


def test_the_hash_does_not_depend_on_key_order_or_time_zone() -> None:
    shifted = datetime(2026, 12, 18, 7, 0, 1, 123456, tzinfo=timezone(timedelta(hours=-3)))
    reordered = _event(1, at=shifted, details={"none": None, "version": "3", "rows": 10})
    assert event_hash(TENANT, reordered) == event_hash(TENANT, _event(1))


def test_a_field_cannot_spill_into_the_next() -> None:
    assert event_hash(TENANT, _event(1, actor_id="ab", action="c.d")) != event_hash(
        TENANT, _event(1, actor_id="a", action="bc.d")
    )


def test_a_day_chains_its_events_in_key_order_from_the_previous_digest() -> None:
    previous = bytes(32)
    events = [_event(2), _event(1), _event(3)]
    sealed = seal_day(TENANT, DAY, previous, events)
    assert isinstance(sealed, DayChain)
    assert [entry.event_id for entry in sealed.entries] == [e.id for e in (_event(1), _event(2), _event(3))]
    assert sealed.previous == previous
    assert sealed.count == 3
    assert sealed.digest != seal_day(TENANT, DAY, b"\x01" * 32, events).digest
    assert sealed.digest != seal_day(TENANT, DAY, previous, events[:2]).digest


def test_events_of_one_instant_are_ordered_by_id() -> None:
    at = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)
    sealed = seal_day(TENANT, DAY, bytes(32), [_event(9, at=at), _event(4, at=at)])
    assert [entry.event_id.int for entry in sealed.entries] == sorted(entry.event_id.int for entry in sealed.entries)


def test_an_empty_day_carries_the_previous_digest() -> None:
    previous = b"\x07" * 32
    sealed = seal_day(TENANT, DAY, previous, [])
    assert sealed.count == 0
    assert sealed.digest == previous


def test_the_first_day_starts_at_the_tenant_genesis() -> None:
    assert genesis(TENANT) != genesis(UUID(int=TENANT.int + 1))
    assert len(genesis(TENANT)) == 32


def test_an_event_of_another_day_is_refused() -> None:
    with pytest.raises(ValueError, match="2026-12-18"):
        seal_day(TENANT, DAY, bytes(32), [_event(1, at=datetime(2026, 12, 19, tzinfo=UTC))])
