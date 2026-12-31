"""The mail's texts: both languages for every kind, and nothing a value could add to the message."""

from __future__ import annotations

import string

import pytest

from horizon.modules.notifications.domain.notices import NoticeKind
from horizon.modules.notifications.domain.templates import TEMPLATES, mail_language, shown
from horizon.modules.notifications.infrastructure.mailer import Mail, SmtpMailer

MAILER = SmtpMailer("127.0.0.1", 1025, "no-reply@horizon.localhost")
LINK = "https://app.example.test/forecast-runs/7c0d1f5e-0000-4000-8000-000000000115"


def mail(**changes: str) -> Mail:
    values = {
        "message_id": "n1",
        "to": "ana@example.test",
        "language": "pt-BR",
        "subject": "Sua previsão terminou",
        "body": "Olá",
    }
    return Mail(**{**values, **changes})


@pytest.mark.parametrize("kind", NoticeKind)
def test_every_kind_has_a_mail_in_both_languages_with_the_same_fields(kind: NoticeKind) -> None:
    texts = TEMPLATES[kind]
    # The mail of a comment, of support access or of purchases has nothing of it but the way to it.
    fields = {"link"} if kind.value.startswith(("comment_", "support_", "urgent_")) else {"scope", "link"}

    assert set(texts) == {"pt-BR", "en"}
    for text in texts.values():
        assert {name for _, name, _, _ in string.Formatter().parse(text.body) if name} == fields
        assert text.subject and "{" not in text.subject
    assert texts["pt-BR"].subject != texts["en"].subject


def test_a_day_is_written_as_the_language_does() -> None:
    assert shown(NoticeKind.SSO_ENDING, "2027-03-01", "pt-BR") == "01/03/2027"
    assert shown(NoticeKind.SSO_ENDING, "2027-03-01", "en") == "March 1, 2027"
    assert shown(NoticeKind.SCIM_KEY_ENDING, "2027-03-01", "pt-BR") == "01/03/2027"
    assert shown(NoticeKind.RUN_FAILED, "2027-03-01", "en") == "2027-03-01"  # a run's scope is what somebody named it


@pytest.mark.parametrize(
    ("chosen", "invited", "language"),
    [
        (None, None, "pt-BR"),
        (None, "en", "en"),
        (None, "pt-BR", "pt-BR"),
        ("pt-BR", "en", "pt-BR"),  # the user's choice wins over the invitation
        ("en", "pt-BR", "en"),
        ("es-419", "pt-BR", "en"),  # no template in Spanish
    ],
)
def test_the_mail_is_in_the_users_language(chosen: str | None, invited: str | None, language: str) -> None:
    assert mail_language(chosen, invited) == language


def test_the_message_reads_as_written_and_asks_for_no_automatic_reply() -> None:
    text = TEMPLATES[NoticeKind.RUN_COMPLETED]["pt-BR"]
    made = MAILER.message(mail(subject=text.subject, body=text.body.format(scope="default", link=LINK)))

    assert (made["To"], made["Subject"]) == ("ana@example.test", "Sua previsão terminou")
    assert made["From"] == "Horizon <no-reply@horizon.localhost>"
    assert (made["Message-ID"], made["Auto-Submitted"]) == ("<n1@horizon.localhost>", "auto-generated")
    assert made.get_content_type() == "text/plain"  # no markup for a value to break
    assert LINK in made.get_content()


@pytest.mark.parametrize(
    "changes",
    [
        {"to": "ana@example.test\r\nBcc: eve@example.test"},
        {"to": "ana@example.test, eve@example.test"},
        {"subject": "Done\r\nBcc: eve@example.test"},
        {"message_id": "n1>\r\nBcc: eve@example.test"},
    ],
)
def test_no_value_adds_a_header_or_a_recipient(changes: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        MAILER.message(mail(**changes))
