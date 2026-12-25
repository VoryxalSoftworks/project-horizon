"""The sender against a TLS server on this machine. The check of the addresses is never switched off: names resolve to
a public address, and only the last hop is led to the server here."""

from __future__ import annotations

import asyncio
import socket
import ssl
import threading
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpcore
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from horizon.modules.webhooks.domain.errors import InvalidWebhookUrl
from horizon.modules.webhooks.infrastructure.sender import (
    HttpsSender,
    Refused,
    SendError,
    Unanswered,
    resolve_name,
)

HOST = "hooks.example.com"
URL = f"https://{HOST}/in;a=b?code=T0KEN"
PUBLIC = "93.184.216.34"
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"


@dataclass
class Network(httpcore.AsyncNetworkBackend):
    """The internet: every address leads to `port` here. `down` answer to nobody."""

    port: int
    down: frozenset[str] = frozenset()
    reached: list[tuple[str, int]] = field(default_factory=list)

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        self.reached.append((host, port))
        if host in self.down:
            raise httpcore.ConnectError
        return await httpcore.AnyIOBackend().connect_tcp("127.0.0.1", self.port, timeout)


@dataclass
class Receiver:
    """Answers `answer`, or nothing at all for None, and keeps what it was sent."""

    answer: bytes | None = OK
    requests: list[bytes] = field(default_factory=list)
    endless: bytes = b""  # repeated after the answer

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(li.split(b":")[1]) for li in head.lower().split(b"\r\n") if li.startswith(b"content-length")
            )
            self.requests.append(head + await reader.readexactly(length))
            if self.answer is None:
                await reader.read()  # until the sender gives up
            else:
                writer.write(self.answer)
                while self.endless:
                    writer.write(self.endless)
                    await writer.drain()
                    await asyncio.sleep(0.01)
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()


def certificate(folder: Path, name: str) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """A server's context with a certificate for `name`, and a client's that trusts it."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(UTC)
    made = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert, private = folder / "cert.pem", folder / "key.pem"
    cert.write_bytes(made.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert, private)
    return server, ssl.create_default_context(cafile=str(cert))


def resolves_to(*addresses: str) -> Callable[[str, int], Awaitable[Sequence[str]]]:
    async def resolve(host: str, port: int) -> Sequence[str]:
        assert (host, port) == (HOST, 443)
        return addresses

    return resolve


def send(
    folder: Path,
    receiver: Receiver,
    *,
    resolve: Callable[[str, int], Awaitable[Sequence[str]]] | None = None,
    name: str = HOST,
    down: frozenset[str] = frozenset(),
    trusted: bool = True,
    timeout: float = 5.0,
) -> tuple[int | SendError, Network]:
    """One request to the receiver: the status or the error, and which addresses were connected to."""

    async def run() -> tuple[int | SendError, Network]:
        server_tls, client_tls = certificate(folder, name)
        server = await asyncio.start_server(receiver.serve, "127.0.0.1", 0, ssl=server_tls)
        network = Network(server.sockets[0].getsockname()[1], down)
        sender = HttpsSender(
            resolve=resolve or resolves_to(PUBLIC),
            network=network,
            tls=client_tls if trusted else None,
            total_timeout=timeout,
        )
        try:
            return await sender.send(URL, {"Horizon-Signature": "t=1,v1=x"}, b"{}"), network
        except SendError as error:
            return error, network
        finally:
            server.close()

    return asyncio.run(run())


def test_the_request_reaches_the_address_that_was_checked(tmp_path: Path) -> None:
    receiver = Receiver()
    status, network = send(tmp_path, receiver)

    assert status == 200
    assert network.reached == [(PUBLIC, 443)]
    [request] = receiver.requests
    assert request.startswith(b"POST /in;a=b?code=T0KEN HTTP/1.1\r\nHost: hooks.example.com\r\n")
    assert b"Horizon-Signature: t=1,v1=x\r\n" in request
    assert request.endswith(b"\r\n\r\n{}")


@pytest.mark.parametrize(
    "addresses",
    [
        ("10.0.0.5",),
        ("127.0.0.1",),
        ("169.254.169.254",),
        ("::1",),
        ("::ffff:169.254.169.254",),
        (PUBLIC, "10.0.0.5"),  # one bad address spoils the name
        ("10.0.0.5", PUBLIC),
    ],
)
def test_a_name_with_an_internal_address_is_never_connected_to(tmp_path: Path, addresses: tuple[str, ...]) -> None:
    receiver = Receiver()
    error, network = send(tmp_path, receiver, resolve=resolves_to(*addresses))

    assert isinstance(error, Unanswered) and error.code == "address_refused"
    assert (network.reached, receiver.requests) == ([], [])


def test_a_name_that_changes_its_address_is_looked_up_once_per_attempt(tmp_path: Path) -> None:
    answers = [(PUBLIC,), ("127.0.0.1",)]  # public when it is checked, internal right after
    asked = []

    async def rebinding(host: str, port: int) -> Sequence[str]:
        asked.append(host)
        return answers[min(len(asked), len(answers)) - 1]

    status, network = send(tmp_path, Receiver(), resolve=rebinding)

    assert (status, asked, network.reached) == (200, [HOST], [(PUBLIC, 443)])


def test_a_redirect_is_a_failure_and_is_not_followed(tmp_path: Path) -> None:
    receiver = Receiver(b"HTTP/1.1 302 Found\r\nLocation: https://169.254.169.254/\r\nContent-Length: 0\r\n\r\n")
    error, network = send(tmp_path, receiver)

    assert isinstance(error, Refused) and (error.code, error.status) == ("http_status", 302)
    assert (len(network.reached), len(receiver.requests)) == (1, 1)


def test_an_error_status_says_nothing_of_the_receivers_words(tmp_path: Path) -> None:
    error, _ = send(tmp_path, Receiver(b"HTTP/1.1 500 Secret words\r\nContent-Length: 5\r\n\r\nwords"))

    assert isinstance(error, Refused) and (error.status, str(error)) == (500, "500")


@pytest.mark.parametrize("trusted", [True, False])
def test_tls_is_verified_for_the_name(tmp_path: Path, trusted: bool) -> None:
    receiver = Receiver()
    error, _ = send(tmp_path, receiver, name="other.example.com" if trusted else HOST, trusted=trusted)

    assert isinstance(error, Unanswered) and error.code == "tls_failed"
    assert receiver.requests == []


def test_a_server_that_never_answers_costs_the_total_time_only(tmp_path: Path) -> None:
    error, _ = send(tmp_path, Receiver(None), timeout=0.5)

    assert isinstance(error, Unanswered) and error.code == "timeout"


def test_headers_that_never_end_do_not_keep_the_sender(tmp_path: Path) -> None:
    error, _ = send(tmp_path, Receiver(b"HTTP/1.1 200 OK\r\n", endless=b"X-More: 1\r\n"), timeout=0.5)

    assert isinstance(error, Unanswered)


def test_a_body_that_never_ends_is_not_read(tmp_path: Path) -> None:
    status, _ = send(tmp_path, Receiver(b"HTTP/1.1 200 OK\r\n\r\n", endless=b"x" * 1000), timeout=2)

    assert status == 200


def test_the_next_address_is_tried_when_one_is_down(tmp_path: Path) -> None:
    other = "8.8.8.8"
    status, network = send(tmp_path, Receiver(), resolve=resolves_to(other, PUBLIC), down=frozenset({other}))
    assert (status, network.reached) == (200, [(other, 443), (PUBLIC, 443)])

    error, _ = send(tmp_path, Receiver(), down=frozenset({PUBLIC}))
    assert isinstance(error, Unanswered) and error.code == "connection_failed"


def test_a_name_without_an_address(tmp_path: Path) -> None:
    async def unknown(host: str, port: int) -> Sequence[str]:
        raise OSError("no such name")

    for resolve in (unknown, resolves_to()):
        error, _ = send(tmp_path, Receiver(), resolve=resolve)
        assert isinstance(error, Unanswered) and error.code == "name_not_found"


def test_a_lookup_that_hangs_holds_none_of_the_threads_others_use(monkeypatch: pytest.MonkeyPatch) -> None:
    release, seen = threading.Event(), []

    def hang(*_args: object, **_kwargs: object) -> list[object]:
        seen.append(threading.current_thread().name)
        release.wait(5)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", hang)

    async def run() -> str:
        sender = HttpsSender(resolve=resolve_name, total_timeout=0.05)
        with pytest.raises(Unanswered, match="timeout"):
            await sender.send(URL, {}, b"{}")
        return await asyncio.to_thread(lambda: threading.current_thread().name)

    try:
        assert not asyncio.run(run()).startswith("webhook-dns")
    finally:
        release.set()
    assert [name.startswith("webhook-dns") for name in seen] == [True]


def test_a_stored_url_is_checked_again() -> None:
    with pytest.raises(InvalidWebhookUrl):
        asyncio.run(HttpsSender().send("http://hooks.example.com/", {}, b"{}"))


def test_proxy_variables_are_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    status, network = send(tmp_path, Receiver())
    assert (status, network.reached) == (200, [(PUBLIC, 443)])
