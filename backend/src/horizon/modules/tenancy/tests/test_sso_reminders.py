"""When the end of a certificate or a client secret is told (issue #546)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

from horizon.modules.tenancy.domain.sso import Connection, Provider, ProviderSettings, SsoStatus, certificate_of
from horizon.modules.tenancy.domain.sso_reminders import Look, look
from horizon.modules.tenancy.tests.test_sso import certificate

LAST = date(2027, 3, 31)
NOON = datetime(2027, 3, 1, 12, tzinfo=UTC)  # 30 days before
WEEK = datetime(2027, 3, 24, 12, tzinfo=UTC)
HOUR = timedelta(hours=1)
MARK_30, MARK_7 = "2027-03-31:30", "2027-03-31:7"


def oidc(last: date | None = LAST) -> Connection:
    settings = ProviderSettings(Provider.ENTRA, client_id="app", directory_id="d")
    return Connection(settings, (), True, last, False, 1, SsoStatus.DONE, None, NOON)


def saml(*ends: datetime) -> Connection:
    given = tuple(certificate_of(certificate(each)) for each in ends)
    return replace(oidc(None), settings=ProviderSettings(Provider.SAML, certificates=given))


def test_each_end_is_told_once_at_30_and_at_7_days() -> None:
    before = look(oidc(), (), NOON - HOUR)
    assert before == Look((), (), NOON)
    first = look(oidc(), before.told, NOON)
    assert first == Look((LAST,), (MARK_30,), WEEK)
    assert look(oidc(), first.told, NOON + HOUR) == Look((), (MARK_30,), WEEK)
    second = look(oidc(), first.told, WEEK)
    assert second == Look((LAST,), (MARK_30, MARK_7), None)
    assert look(oidc(), second.told, WEEK + HOUR).tell == ()


def test_a_missed_day_is_told_late_and_once() -> None:
    late = look(oidc(), (), NOON + timedelta(days=3))
    assert (late.tell, late.next_at) == ((LAST,), WEEK)
    both = look(oidc(), (), WEEK + timedelta(days=1))
    assert (both.tell, both.told) == ((LAST,), (MARK_30, MARK_7))  # one notice, not two
    assert look(oidc(), (MARK_30,), WEEK + timedelta(days=2)).tell == (LAST,)


def test_an_end_that_is_past_is_not_told() -> None:
    on_the_day = datetime(2027, 3, 31, 12, tzinfo=UTC)
    assert look(oidc(), (), on_the_day).tell == (LAST,)
    assert look(oidc(), (), on_the_day + timedelta(days=1)) == Look((), (MARK_30, MARK_7), None)


def test_a_new_certificate_starts_again() -> None:
    old, new = datetime(2027, 3, 31, 9, tzinfo=UTC), datetime(2028, 3, 31, 9, tzinfo=UTC)
    told = look(saml(old), (), WEEK).told
    both = look(saml(old, new), told, WEEK)
    assert (both.tell, both.next_at) == ((), datetime(2028, 3, 1, 12, tzinfo=UTC))
    after = look(saml(new), told, WEEK)
    assert (after.tell, after.told) == ((), ())  # the mark of the old one goes with it


def test_two_certificates_that_end_together_are_told_once() -> None:
    assert look(saml(datetime(2027, 3, 31, 9, tzinfo=UTC), datetime(2027, 3, 31, 18, tzinfo=UTC)), (), NOON).tell == (
        LAST,
    )


def test_a_certificate_that_ends_at_midnight_ends_the_day_before() -> None:
    assert look(saml(datetime(2027, 4, 1, tzinfo=UTC)), (), NOON).tell == (LAST,)


def test_a_connection_that_is_off_reminds_nobody() -> None:
    off = replace(oidc(), enabled=False)
    assert look(off, (MARK_30,), WEEK) == Look((), (MARK_30,), None)
    assert look(oidc(), (MARK_30,), WEEK).tell == (LAST,)  # on again: what was told is not told again


def test_a_secret_without_an_end_reminds_nobody() -> None:
    assert look(oidc(None), (), NOON) == Look((), (), None)
