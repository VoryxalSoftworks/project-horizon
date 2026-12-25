"""One signed request to a customer's URL (08-multi-tenancy-and-security §9.2).

The address is the customer's choice, so the network has to be protected from it. The name is resolved here, once, at
every attempt. It is refused if any of its addresses is not public, and the connection goes to an address that was
checked: DNS that changes its answer in between changes nothing. TLS is verified for the name. `httpcore` is used
directly because it follows no redirect, reads no proxy variable, and is not traced, unlike `httpx` here, whose spans
would hold the URL.
"""

from __future__ import annotations

import asyncio
import socket
import ssl
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor

import httpcore

from horizon.modules.webhooks.domain.targets import PORT, checked_url, host_of, is_public, target_of

TOTAL_TIMEOUT = 10.0  # seconds: the name, the connection, the request and the status
CONNECT_TIMEOUT = 3.0  # per address
# A lookup cannot be cancelled: its thread stays until the system's resolver gives up, after the attempt did. These
# threads are apart, and more than the attempts at once, so that names nobody answers for never take the process's
# shared ones, which the key service and the database need too.
_LOOKUPS = ThreadPoolExecutor(max_workers=128, thread_name_prefix="webhook-dns")

type Resolve = Callable[[str, int], Awaitable[Sequence[str]]]


class SendError(Exception):
    """An attempt that failed. `code` goes to the log; nothing the receiver said does."""

    code = "send_failed"


class Unanswered(SendError):
    """No answer came: the endpoint's other deliveries would only wait for it too."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Refused(SendError):
    """The endpoint answered, with something else than 2xx."""

    code = "http_status"

    def __init__(self, status: int) -> None:
        super().__init__(str(status))
        self.status = status


class _NameNotFound(Exception):
    pass


class _AddressRefused(Exception):
    pass


async def resolve_name(host: str, port: int) -> Sequence[str]:
    """Every address of `host`, in the order the system prefers."""
    found = await asyncio.get_running_loop().run_in_executor(
        _LOOKUPS, lambda: socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    )
    return list(dict.fromkeys(str(entry[4][0]) for entry in found))


class PublicOnly(httpcore.AsyncNetworkBackend):
    """Connects to a name only at its public addresses."""

    def __init__(self, resolve: Resolve, network: httpcore.AsyncNetworkBackend) -> None:
        self._resolve = resolve
        self._network = network

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        try:
            addresses = await self._resolve(host, port)
        except (OSError, UnicodeError):
            raise _NameNotFound from None
        if not addresses:
            raise _NameNotFound
        if not all(is_public(address) for address in addresses):
            raise _AddressRefused
        failure: Exception | None = None
        for address in addresses:  # the checked address itself: the name is not looked up again
            try:
                return await self._network.connect_tcp(
                    address, port, timeout, local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                failure = error
        assert failure is not None
        raise failure

    async def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None
    ) -> httpcore.AsyncNetworkStream:
        raise _AddressRefused

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class HttpsSender:
    """Sends to the internet. The arguments are for tests; the check of the addresses has no switch."""

    def __init__(
        self,
        *,
        resolve: Resolve = resolve_name,
        network: httpcore.AsyncNetworkBackend | None = None,
        tls: ssl.SSLContext | None = None,
        total_timeout: float = TOTAL_TIMEOUT,
    ) -> None:
        self._backend = PublicOnly(resolve, network or httpcore.AnyIOBackend())
        self._tls = tls or httpcore.default_ssl_context()
        self._total = total_timeout

    async def send(self, url: str, headers: Mapping[str, str], body: bytes) -> int:
        """POST `body` and return the 2xx status. Raises a `SendError` for anything else."""
        checked_url(url)  # it was, when it was stored
        try:
            async with asyncio.timeout(self._total):
                status = await self._post(url, headers, body)
        except (TimeoutError, httpcore.TimeoutException):
            raise Unanswered("timeout") from None
        except _NameNotFound:
            raise Unanswered("name_not_found") from None
        except _AddressRefused:
            raise Unanswered("address_refused") from None
        except (httpcore.NetworkError, httpcore.ProtocolError) as error:
            raise Unanswered("tls_failed" if _is_tls(error) else "connection_failed") from None
        if not 200 <= status < 300:
            raise Refused(status)
        return status

    async def _post(self, url: str, headers: Mapping[str, str], body: bytes) -> int:
        # Taken apart here: httpcore's own reading of a URL drops what follows a `;`.
        address = httpcore.URL(scheme="https", host=host_of(url), port=PORT, target=target_of(url))
        limits = {"connect": CONNECT_TIMEOUT, "read": self._total, "write": self._total, "pool": self._total}
        async with (
            httpcore.AsyncConnectionPool(ssl_context=self._tls, network_backend=self._backend) as pool,
            # Only the status is read. What follows it is dropped with the connection.
            pool.stream(
                "POST", address, headers=list(headers.items()), content=body, extensions={"timeout": limits}
            ) as answer,
        ):
            return answer.status


def _is_tls(error: BaseException | None) -> bool:
    while error is not None:
        if isinstance(error, ssl.SSLError):
            return True
        error = error.__cause__ or error.__context__
    return False
