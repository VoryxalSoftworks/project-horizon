"""The SMTP conversation, against a server of the test's own on this machine: what each answer means for the mail."""

from __future__ import annotations

import socketserver
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace

import pytest

from horizon.modules.notifications.infrastructure.mailer import (
    Mail,
    MailDeferred,
    MailError,
    MailRefused,
    MailServerDown,
    SmtpMailer,
)

MAIL = Mail("n1", "ana@example.test", "en", "Your forecast is ready", "Hello")
CLOSE = "close"  # an answer that ends the connection


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, answers: dict[str, str]) -> None:
        super().__init__(("127.0.0.1", 0), Conversation)
        self.answers = {
            "GREETING": "220 test",
            "EHLO": "250 test",
            "MAIL": "250 ok",
            "RCPT": "250 ok",
            "DATA": "354 go on",
            ".": "250 taken",
            "RSET": "250 ok",
            "QUIT": "221 bye",
            **answers,
        }
        self.taken: list[str] = []


class Conversation(socketserver.StreamRequestHandler):
    server: Server

    def handle(self) -> None:
        if not self._answer("GREETING"):
            return
        while line := self.rfile.readline().decode().strip():
            command = line.split(" ", 1)[0].upper()
            if not self._answer(command):
                return
            if command == "DATA" and self.server.answers["DATA"].startswith("354"):
                body = []
                while (part := self.rfile.readline().decode()) != ".\r\n":
                    body.append(part)
                self.server.taken.append("".join(body))
                if not self._answer("."):
                    return
            if command == "QUIT":
                return

    def _answer(self, command: str) -> bool:
        answer = self.server.answers.get(command, "502 unknown")
        if answer == CLOSE:
            return False
        self.wfile.write(f"{answer}\r\n".encode())
        return True


@contextmanager
def smtp(**answers: str) -> Iterator[tuple[SmtpMailer, Server]]:
    renamed = {"." if name == "END" else name: answer for name, answer in answers.items()}
    with Server(renamed) as server:
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        try:
            yield SmtpMailer("127.0.0.1", server.server_address[1], "no-reply@horizon.localhost"), server
        finally:
            server.shutdown()


def test_a_mail_the_server_takes_is_sent_once() -> None:
    with smtp() as (mailer, server):
        mailer.send(MAIL)
        assert len(server.taken) == 1
        assert "Subject: Your forecast is ready" in server.taken[0]


@pytest.mark.parametrize("answer", ["451 not now", CLOSE])
def test_a_server_that_ends_the_session_badly_still_took_the_mail(answer: str) -> None:
    """Otherwise the mail would go again."""
    with smtp(QUIT=answer) as (mailer, server):
        mailer.send(MAIL)
        assert len(server.taken) == 1


@pytest.mark.parametrize(
    ("answers", "error", "code"),
    [
        ({"RCPT": "550 ana@example.test is unknown"}, MailRefused, "smtp_550"),
        ({"RCPT": "450 mailbox busy"}, MailDeferred, "smtp_450"),
        ({"END": "554 looks like spam"}, MailRefused, "smtp_554"),
        ({"END": "452 disk full"}, MailDeferred, "smtp_452"),
        ({"MAIL": "553 sender not allowed"}, MailServerDown, "smtp_553"),  # every mail has this sender
        ({"GREETING": "421 too busy"}, MailServerDown, "smtp_421"),
        ({"GREETING": CLOSE}, MailServerDown, "unreachable"),
        ({"END": CLOSE}, MailServerDown, "connection_lost"),
    ],
)
def test_what_the_server_answers_decides_whether_to_try_again(
    answers: dict[str, str], error: type[MailError], code: str
) -> None:
    with smtp(**answers) as (mailer, _), pytest.raises(MailError) as raised:
        mailer.send(MAIL)

    assert (type(raised.value), raised.value.code) == (error, code)
    assert "ana" not in str(raised.value)  # never the server's words


def test_an_address_no_header_can_hold_is_refused_for_good() -> None:
    with smtp() as (mailer, server):
        with pytest.raises(MailRefused, match="not_sendable"):
            mailer.send(replace(MAIL, to="ana..b@example.test"))
        assert server.taken == []


def test_no_server_is_an_outage() -> None:
    with smtp() as (mailer, _):
        pass
    with pytest.raises(MailServerDown, match="unreachable"):
        mailer.send(MAIL)


def test_a_server_without_tls_gets_no_mail_when_tls_is_asked_for() -> None:
    with smtp() as (plain, server):
        mailer = SmtpMailer("127.0.0.1", plain._port, "no-reply@horizon.localhost", starttls=True)
        with pytest.raises(MailServerDown, match="unreachable"):
            mailer.send(MAIL)
        assert server.taken == []
