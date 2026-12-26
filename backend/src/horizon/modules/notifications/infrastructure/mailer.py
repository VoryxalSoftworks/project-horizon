"""Sending one mail over SMTP. What went wrong is a code, never the server's words, which may repeat the address."""

from __future__ import annotations

import contextlib
import smtplib
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime

from horizon.core.settings import Settings, SettingsError

TIMEOUT = 10.0  # seconds, for each exchange with the server
_PERMANENT = range(500, 600)


class MailError(Exception):
    """The mail was not taken. `code` is safe to keep and to log."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class MailRefused(MailError):
    """The server refuses this mail for good: trying again cannot change it."""


class MailDeferred(MailError):
    """The server does not take this mail now."""


class MailServerDown(MailError):
    """The server takes no mail now, whoever it is for: unreachable, or it refuses this sender."""


@dataclass(frozen=True, slots=True)
class Mail:
    message_id: str  # the same for every attempt, so a mailbox can tell a repeated mail
    to: str
    language: str
    subject: str
    body: str


class SmtpMailer:
    def __init__(
        self,
        host: str,
        port: int,
        sender: str,
        *,
        login: tuple[str, str] | None = None,
        starttls: bool = False,
        over_tls: bool = False,
    ) -> None:
        self._host, self._port, self._sender, self._login = host, port, sender, login
        self._starttls, self._over_tls = starttls, over_tls

    @classmethod
    def from_settings(cls, settings: Settings) -> SmtpMailer:
        if settings.smtp_host is None or settings.smtp_from is None:
            raise SettingsError("invalid configuration: set HORIZON_SMTP_HOST and HORIZON_SMTP_FROM")
        login = None
        if settings.smtp_user is not None and settings.smtp_password is not None:
            login = (settings.smtp_user, settings.smtp_password.get_secret_value())
        return cls(
            settings.smtp_host,
            settings.smtp_port,
            settings.smtp_from,
            login=login,
            starttls=settings.smtp_starttls,
            over_tls=settings.smtp_ssl,
        )

    def message(self, mail: Mail) -> EmailMessage:
        """The mail as it is sent. `EmailMessage` raises `ValueError` for a header with a line break."""
        made = EmailMessage(policy=SMTP)
        made["From"] = Address("Horizon", addr_spec=self._sender)
        made["To"] = Address(addr_spec=mail.to)
        made["Subject"] = mail.subject
        made["Date"] = format_datetime(datetime.now(UTC))
        made["Message-ID"] = f"<{mail.message_id}@{self._sender.rpartition('@')[2]}>"
        made["Content-Language"] = mail.language
        made["Auto-Submitted"] = "auto-generated"  # RFC 3834: no out-of-office replies
        made.set_content(mail.body)
        return made

    def send(self, mail: Mail) -> None:
        """Hand the mail to the server. Blocks: call it in a thread. Raises a `MailError`."""
        try:
            message = self.message(mail)
        except ValueError:  # an address that no header can hold, such as one with two dots in a row
            raise MailRefused("not_sendable") from None
        try:
            server = self._connect()
        except smtplib.SMTPResponseException as error:
            raise MailServerDown(f"smtp_{error.smtp_code}") from None
        except (OSError, smtplib.SMTPException):  # no route, no answer in time, a certificate that does not check
            raise MailServerDown("unreachable") from None
        try:
            server.send_message(message, from_addr=self._sender, to_addrs=[mail.to])
        except smtplib.SMTPRecipientsRefused as error:
            code = next(iter(error.recipients.values()))[0]
            raise _of_mail(code) from None
        except smtplib.SMTPDataError as error:
            raise _of_mail(error.smtp_code) from None
        except smtplib.SMTPResponseException as error:  # the sender, or the greeting
            raise MailServerDown(f"smtp_{error.smtp_code}") from None
        except (OSError, smtplib.SMTPException):
            raise MailServerDown("connection_lost") from None
        finally:
            # The mail was taken or refused by now: a server that ends the session badly changes neither.
            with contextlib.suppress(OSError, smtplib.SMTPException):
                server.quit()
            server.close()

    def _connect(self) -> smtplib.SMTP:
        if self._over_tls:
            context = ssl.create_default_context()
            server: smtplib.SMTP = smtplib.SMTP_SSL(self._host, self._port, timeout=TIMEOUT, context=context)
        else:
            server = smtplib.SMTP(self._host, self._port, timeout=TIMEOUT)
        try:
            if self._starttls:
                server.starttls(context=ssl.create_default_context())
            if self._login is not None:
                server.login(*self._login)
        except BaseException:
            server.close()
            raise
        return server


def _of_mail(code: int) -> MailError:
    return MailRefused(f"smtp_{code}") if code in _PERMANENT else MailDeferred(f"smtp_{code}")
