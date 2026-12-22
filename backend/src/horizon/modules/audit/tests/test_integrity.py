from dataclasses import replace
from datetime import UTC, date, datetime
from uuid import UUID

from horizon.modules.audit.domain.chain import DayChain, genesis, seal_day
from horizon.modules.audit.domain.event import ActorType, Event
from horizon.modules.audit.domain.integrity import Finding, FindingKind, compare_day

TENANT = UUID("01890000-0000-7000-8000-000000000001")
DAY = date(2026, 12, 18)
START = genesis(TENANT)


def _event(n: int, action: str = "upload.requested") -> Event:
    return Event(
        id=UUID(int=n),
        occurred_at=datetime(2026, 12, 18, 10, 0, n, tzinfo=UTC),
        actor_type=ActorType.SYSTEM,
        actor_id="workflow-1",
        action=action,
        target_type="upload",
        target_id="u-1",
    )


def _day(*events: Event, previous: bytes = START) -> DayChain:
    return seal_day(TENANT, DAY, previous, list(events))


def test_an_unchanged_day_has_no_finding() -> None:
    sealed = _day(_event(1), _event(2))
    assert compare_day(_day(_event(1), _event(2)), sealed, expected_previous=START) == []


def test_changed_missing_and_added_events_are_named() -> None:
    sealed = _day(_event(1), _event(2), _event(3))
    logged = _day(_event(1), _event(2, "upload.completed"), _event(4))
    assert compare_day(logged, sealed, expected_previous=START) == [
        Finding(TENANT, DAY, FindingKind.CHANGED, UUID(int=2)),
        Finding(TENANT, DAY, FindingKind.MISSING, UUID(int=3)),
        Finding(TENANT, DAY, FindingKind.ADDED, UUID(int=4)),
    ]


def test_a_day_without_a_digest_is_a_finding() -> None:
    assert compare_day(_day(), None, expected_previous=START) == [Finding(TENANT, DAY, FindingKind.NO_DIGEST)]


def test_a_digest_that_does_not_follow_the_previous_day_is_a_broken_chain() -> None:
    sealed = _day(_event(1), previous=b"\x01" * 32)
    assert compare_day(_day(_event(1)), sealed, expected_previous=START) == [Finding(TENANT, DAY, FindingKind.CHAIN)]


def test_a_digest_that_does_not_match_its_own_events_is_a_broken_chain() -> None:
    forged = replace(_day(_event(1)), digest=b"\x02" * 32)
    assert compare_day(_day(_event(1)), forged, expected_previous=START) == [Finding(TENANT, DAY, FindingKind.CHAIN)]


def test_a_rewritten_digest_is_named() -> None:
    sealed = _day(_event(1))
    assert compare_day(_day(_event(1)), sealed, expected_previous=START, versions=2) == [
        Finding(TENANT, DAY, FindingKind.REWRITTEN)
    ]


def test_without_the_previous_digest_only_the_day_itself_is_compared() -> None:
    sealed = _day(_event(1), previous=b"\x01" * 32)
    assert compare_day(_day(_event(1)), sealed, expected_previous=None) == []
