from dataclasses import replace
from datetime import UTC, date, datetime, timedelta, timezone
from uuid import UUID

import pytest

from horizon.modules.audit.domain.address import covered_proof
from horizon.modules.audit.domain.chain import (
    DayChain,
    DigestFormat,
    chain_digest,
    event_hash,
    genesis,
    link,
    reseal_day,
    seal_day,
)
from horizon.modules.audit.domain.event import ActorType, Event, HashFormat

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


def _proved(n: int, form: HashFormat = HashFormat.PROOF) -> Event:
    """As the database keeps it: with a salt and the proof."""
    event = replace(_event(n), address_salt=bytes(range(32)), hash_format=form)
    return replace(event, address_proof=covered_proof(event))


def _cleared(event: Event) -> Event:
    gone = replace(event, ip=None, user_agent=None, address_salt=None)
    return replace(gone, request_id=None, trace_id=None) if event.hash_format is HashFormat.PLAIN else gone


def test_the_hashes_match_the_reference_vectors() -> None:
    # A change to an encoding breaks every stored digest: add a format instead of editing these values.
    assert event_hash(TENANT, _event(1), DigestFormat.PLAIN).hex() == (
        "a39459c7275f6cdb9b5383f0c6d31a7331727cab66227803c0260826f4c275b6"
    )
    assert event_hash(TENANT, _proved(1)).hex() == ("d92d5f46c5e116c452bd1bd744b6e67b34830cef7475149676226d076d5997d5")
    assert (
        event_hash(TENANT, _proved(1, HashFormat.PLAIN)).hex()
        == "75d7bb907cf85f68c35b12d9cb49af528553398b75ce15f7680c243027a8a822"
    )


COLUMNS: dict[str, object] = {
    "id": UUID(int=9),
    "occurred_at": datetime(2026, 12, 18, 10, 0, 1, 123457, tzinfo=UTC),
    "actor_type": ActorType.SYSTEM,
    "actor_id": "subject-2",
    "action": "upload.completed",
    "target_type": "batch",
    "target_id": "u-2",
    "details": {"rows": 11, "version": "3", "none": None},
    "request_id": "req-2",
    "trace_id": "1" * 32,
}
ADDRESS: dict[str, object] = {"ip": "10.0.0.2", "user_agent": "", "address_salt": bytes(32)}


@pytest.mark.parametrize(
    ("event", "form"),
    [
        (_event(1), DigestFormat.PLAIN),
        (_proved(1), DigestFormat.PROOF),
        (_proved(1, HashFormat.PLAIN), DigestFormat.PROOF),
    ],
)
def test_every_column_is_in_the_hash(event: Event, form: DigestFormat) -> None:
    columns = COLUMNS | ADDRESS
    if form is DigestFormat.PLAIN:
        del columns["address_salt"]  # came later
    else:
        columns["hash_format"] = HashFormat(3 - event.hash_format)
    variants = {name: event_hash(TENANT, replace(event, **{name: value}), form) for name, value in columns.items()}  # type: ignore[arg-type]
    variants["tenant"] = event_hash(UUID(int=TENANT.int + 1), event, form)
    assert event_hash(TENANT, event, form) not in variants.values()
    assert len(set(variants.values())) == len(variants)


@pytest.mark.parametrize("form", HashFormat)
def test_a_cleared_event_has_the_same_hash_and_still_proves_every_other_column(form: HashFormat) -> None:
    event = _proved(1, form)
    cleared = _cleared(event)
    assert cleared.address_cleared and not event.address_cleared
    assert event_hash(TENANT, cleared) == event_hash(TENANT, event)
    columns = COLUMNS | {"address_proof": bytes(32), "hash_format": HashFormat(3 - form)} | ADDRESS
    for name, value in columns.items():
        assert event_hash(TENANT, replace(cleared, **{name: value})) != event_hash(TENANT, event), name  # type: ignore[arg-type]


@pytest.mark.parametrize("form", HashFormat)
def test_an_event_cleared_in_part_has_another_hash(form: HashFormat) -> None:
    event = _proved(1, form)
    names = ["ip", "user_agent", "address_salt"] + (["request_id", "trace_id"] if form is HashFormat.PLAIN else [])
    for left in names:
        part = replace(_cleared(event), **{left: getattr(event, left)})
        assert event_hash(TENANT, part) != event_hash(TENANT, event), left


def test_an_event_without_an_address_has_no_proof_and_loses_nothing() -> None:
    event = _event(1, ip=None, user_agent=None)
    assert covered_proof(event) is None and not event.address_cleared
    invented = replace(event, address_proof=bytes(32))
    assert event_hash(TENANT, invented) != event_hash(TENANT, event)


def test_the_proof_tells_addresses_apart() -> None:
    addresses = [None, "10.0.0.1", "10.0.0.1/24", "::a00:1", "::ffff:10.0.0.1"]
    proofs = {covered_proof(replace(_proved(1), ip=ip)) for ip in addresses}
    assert len(proofs) == len(addresses)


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


def test_a_day_sealed_again_covers_its_first_digest_and_only_what_did_not_change() -> None:
    old = [_proved(n, HashFormat.PLAIN) for n in (1, 2, 3, 4)]
    first = seal_day(TENANT, DAY, bytes(32), [*old[:3], _proved(5)], DigestFormat.PLAIN)
    previous = b"\x07" * 32
    logged = [
        old[0],
        replace(old[1], details={"rows": 11}),  # changed since it was sealed
        replace(old[2], address_proof=bytes(32)),  # nothing would prove it once its address is gone
        old[3],  # added after the seal
        _proved(5),  # sealed in the first format, though written since: its ids would stay
    ]
    again = reseal_day(first, previous, logged)
    assert [entry.event_id for entry in again.entries] == [old[0].id]
    assert again.replaces == first.digest
    assert again.digest == link(link(previous, first.digest), event_hash(TENANT, _cleared(old[0])))
    assert again.digest == chain_digest(previous, again.entries, first.digest)
