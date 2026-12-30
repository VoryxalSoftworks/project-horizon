"""When the end of a directory's key is told (issue #592)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

from horizon.modules.identity.domain.key_reminders import EndingKey, Look, look

LAST = date(2027, 3, 31)
NOON = datetime(2027, 3, 1, 12, tzinfo=UTC)  # 30 days before
WEEK = datetime(2027, 3, 24, 12, tzinfo=UTC)
HOUR, DAY = timedelta(hours=1), timedelta(days=1)
END = datetime(2027, 3, 31, 15, tzinfo=UTC)


def key(end: datetime = END, *, lasts: int = 365, used: datetime | None = None, told: int | None = None) -> EndingKey:
    return EndingKey(uuid4(), end - lasts * DAY, end, used, told)


def after(seen: EndingKey, found: Look) -> EndingKey:
    """The key as the look leaves it."""
    told: dict[UUID, int] = dict(found.told)
    return replace(seen, reminded_days=told.get(seen.id, seen.reminded_days))


def test_each_end_is_told_once_at_30_and_at_7_days() -> None:
    one = key()
    assert look([one], NOON - HOUR) == Look((), {}, NOON)
    first = look([one], NOON)
    assert first == Look((LAST,), {one.id: 30}, WEEK)
    one = after(one, first)
    assert look([one], NOON + HOUR) == Look((), {}, WEEK)
    second = look([one], WEEK)
    assert second == Look((LAST,), {one.id: 7}, None)
    assert look([after(one, second)], WEEK + HOUR) == Look((), {}, None)


def test_a_missed_day_is_told_late_and_once() -> None:
    one = key()
    late = look([one], NOON + 3 * DAY)
    assert (late.tell, late.next_at) == ((LAST,), WEEK)
    both = look([one], WEEK + DAY)
    assert both == Look((LAST,), {one.id: 7}, None)  # one notice, not two
    assert look([after(one, both)], WEEK + 2 * DAY).tell == ()


def test_a_key_that_ended_is_not_told_of() -> None:
    assert look([key()], END - HOUR).tell == (LAST,)
    assert look([key()], END) == Look((), {}, None)


def test_the_last_day_of_a_key_that_ends_at_midnight_is_the_day_before() -> None:
    assert key(datetime(2027, 4, 1, tzinfo=UTC)).last_day == LAST


def test_a_revoked_key_reminds_nobody() -> None:
    assert look([], NOON) == Look((), {}, None)  # only keys that are not revoked are looked at


def test_a_replaced_key_reminds_until_the_directory_uses_the_new_one() -> None:
    old = key(used=NOON - 2 * DAY)
    new = key(END + 300 * DAY)
    assert look([old, new], NOON).tell == (LAST,)  # made, and not set at the provider
    in_doubt = replace(new, last_used_at=NOON - 2 * DAY + HOUR)  # both are in use, as far as it can be told
    assert look([old, in_doubt], NOON).tell == (LAST,)
    used = replace(new, last_used_at=NOON - HOUR)
    assert look([old, used], NOON) == Look((), {}, NOON + DAY)
    assert look([replace(old, last_used_at=None), used], NOON).tell == ()
    assert look([old], NOON + HOUR).tell == (LAST,)  # the new one was revoked: the old one is needed again


def test_a_call_on_the_day_a_key_was_made_does_not_replace_the_old_one() -> None:
    """The provider's own test of a key, which nobody may have saved."""
    old = key(used=NOON - 20 * DAY)
    made = NOON - 5 * DAY
    tested = EndingKey(uuid4(), made, made + 365 * DAY, made + HOUR, None)
    assert look([old, tested], NOON).tell == (LAST,)
    assert look([replace(old, last_used_at=None), tested], NOON).tell == (LAST,)
    assert look([old, replace(tested, last_used_at=made + DAY)], NOON).tell == ()


def test_a_replaced_key_that_the_directory_goes_back_to_is_told_of() -> None:
    """Also after both times passed: the look comes back every day until the key ends."""
    old, new = key(used=NOON - 20 * DAY), key(END + 300 * DAY, used=WEEK - 2 * DAY)
    assert look([old, new], WEEK).next_at == WEEK + DAY
    assert look([old, new], WEEK + HOUR) == Look((), {}, WEEK + DAY)
    again = replace(old, last_used_at=WEEK + HOUR)
    assert look([again, new], WEEK + DAY).tell == (LAST,)


def test_a_key_that_ends_first_replaces_nothing() -> None:
    old = key(used=NOON - 20 * DAY)
    sooner = key(END - DAY, used=NOON - HOUR)
    assert look([old, sooner], NOON).tell == (LAST - DAY, LAST)


def test_two_keys_that_end_on_one_day_are_told_of_together() -> None:
    both = [key(), key(END + HOUR)]
    seen = look(both, NOON)
    assert (seen.tell, seen.told) == ((LAST,), {each.id: 30 for each in both})


def test_a_short_key_is_not_told_of_at_once() -> None:
    twenty, five = key(lasts=20), key(lasts=5)
    assert look([twenty], twenty.created_at) == Look((), {}, WEEK)
    assert look([twenty], WEEK).tell == (LAST,)
    assert look([five], five.created_at) == Look((), {}, None)
    assert look([key(lasts=30)], NOON + 4 * HOUR).tell == ()
    for hour in range(24):  # whatever the hour it was made at
        end = datetime(2027, 3, 31, hour, tzinfo=UTC)
        assert [key(end, lasts=days).marks() for days in (7, 8, 30, 31)] == [[], [7], [7], [30, 7]]
        eight = key(end, lasts=8)
        assert look([eight], eight.created_at).next_at == eight.told_at(7)
